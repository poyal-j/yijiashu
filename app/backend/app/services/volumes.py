"""分册独立书目（方案 B）：新增分册 / 把现有复本拆为独立分册。

- 分册是一条独立 Edition（允许与同套其他分册共用 ISBN），用品套 set_id 分组；
- 每册独立编辑题名/封面/资料/电子书/重点/状态/位置；
- 新分册继承源书目的资料、作者/标签与封面（复制独立封面文件），不继承电子书/查询任务；
- 普通同书多本仍走“新增复本”；本模块只处理“新增分册”和“拆为分册”。
"""
from __future__ import annotations

import copy as copy_module
import hashlib
import logging
import uuid
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..config import get_settings
from ..constants import COPY_ON_SHELF, JOB_QUEUED, JOB_RUNNING
from ..db import utcnow
from ..errors import AppError, conflict, not_found
from ..models import (
    BookSet,
    Copy,
    Edition,
    EditionContributor,
    EditionTag,
    Job,
    P0Sample,
    ShelfLevel,
    User,
)
from .audit import record_audit
from .copies import COPY_LOCK, _next_order
from .scan import _LOCK as SCAN_LOCK
from .serializers import copy_dict, edition_detail

logger = logging.getLogger("yijiashu.volumes")

MAX_VOLUME_LABEL_LEN = 64
MAX_VOLUME_NUMBER = 99


# ---------------------------------------------------------------------------
# 校验/内部工具
# ---------------------------------------------------------------------------
def _norm_label(raw: Any, *, field: str = "volume_label", required: bool = True) -> str | None:
    if raw is None:
        if required:
            raise AppError(422, "VALIDATION_ERROR", "请填写分册标签（如 上册 / 下册 / 第2册）", {"field": field})
        return None
    if not isinstance(raw, str):
        raise AppError(422, "VALIDATION_ERROR", "分册标签必须是文本", {"field": field})
    text = raw.strip()
    if not text:
        if required:
            raise AppError(422, "VALIDATION_ERROR", "请填写分册标签（如 上册 / 下册 / 第2册）", {"field": field})
        return None
    if len(text) > MAX_VOLUME_LABEL_LEN:
        raise AppError(422, "VALIDATION_ERROR", f"分册标签不能超过 {MAX_VOLUME_LABEL_LEN} 个字", {"field": field})
    return text


def _norm_int(raw: Any, *, field: str) -> int | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, bool):
        raise AppError(422, "VALIDATION_ERROR", "分册序号/总数必须是数字", {"field": field})
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise AppError(422, "VALIDATION_ERROR", "分册序号/总数必须是数字", {"field": field})
    if value < 1 or value > MAX_VOLUME_NUMBER:
        raise AppError(422, "VALIDATION_ERROR", f"分册序号/总数须在 1–{MAX_VOLUME_NUMBER} 之间", {"field": field})
    return value


def _check_index_total(index: int | None, total: int | None, *, prefix: str = "") -> None:
    if index is not None and total is not None and index > total:
        idx_field = f"{prefix}volume_index" if prefix else "volume_index"
        raise AppError(
            422,
            "VALIDATION_ERROR",
            f"分册序号（{index}）不能大于分册总数（{total}）",
            {"field": idx_field},
        )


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


def _guard_source(db: Session, source: Edition, *, action_label: str) -> None:
    if source.deleted_at is not None:
        raise not_found("书目不存在")
    if _p0_count(db, source.id) > 0:
        raise conflict(
            "P0_FROZEN",
            f"该书目关联已归档的 P0/A01 验证样本，为保持验收记录完整，不能{action_label}",
        )
    active = _active_job(db, source.id)
    if active is not None:
        raise conflict(
            "ACTIVE_JOB",
            f"该书的资料查询正在进行中，请等待查询完成后再{action_label}",
            {"job_id": active.id, "status": active.status},
        )


def _ensure_set(db: Session, source: Edition, *, total: int | None) -> tuple[BookSet, bool]:
    """沿用源书目的套装；没有则按书名查找/创建，并把源书目归入。返回 (set, 是否新建)。"""
    set_row = db.get(BookSet, source.set_id) if source.set_id else None
    if set_row is not None:
        if total is not None:
            set_row.total_volumes = total
        return set_row, False
    name = (source.title or f"书目 #{source.id}").strip()[:200] or f"书目 #{source.id}"
    set_row = db.scalar(select(BookSet).where(BookSet.name == name))
    created = False
    if set_row is None:
        set_row = BookSet(name=name, total_volumes=total, note=None)
        db.add(set_row)
        db.flush()
        created = True
    elif total is not None:
        set_row.total_volumes = total
    source.set_id = set_row.id
    return set_row, created


def _clone_cover(source: Edition, new_id: int, covers_path: Path) -> str | None:
    """把源封面复制为属于新书目的独立文件；失败返回 None（不阻塞建分册）。"""
    if not source.cover_path:
        return None
    src = covers_path / Path(source.cover_path).name
    tmp: Path | None = None
    try:
        if not src.is_file():
            return None
        data = src.read_bytes()
        digest = hashlib.sha1(data).hexdigest()[:10]
        manual = "_manual_" in src.name
        name = f"cover_{new_id}_manual_{digest}.jpg" if manual else f"cover_{new_id}_{digest}.jpg"
        target = covers_path / name
        tmp = covers_path / f".{name}.tmp"
        tmp.write_bytes(data)
        tmp.replace(target)
        return name
    except Exception as exc:  # pragma: no cover - 文件系统异常兜底
        logger.warning("clone cover failed source=%s new=%s: %s", source.id, new_id, exc)
        if tmp is not None:
            try:
                tmp.unlink(missing_ok=True)
            except Exception:
                pass
        return None


def _clone_edition(
    db: Session,
    source: Edition,
    *,
    volume_label: str,
    volume_index: int | None,
    volume_total: int | None,
    set_id: int,
    now,
) -> Edition:
    """克隆源书目资料为一条新的独立分册（同 ISBN、同套装；不复制电子书/查询/任务）。"""
    source_has_ebooks = bool(source.ebooks)
    ebook_status = "missing" if source_has_ebooks or source.ebook_status == "have" else source.ebook_status
    new = Edition(
        isbn13=source.isbn13,
        isbn10=source.isbn10,
        raw_isbn=source.raw_isbn,
        title=source.title,
        subtitle=source.subtitle,
        original_title=source.original_title,
        edition_statement=source.edition_statement,
        publisher=source.publisher,
        publish_date=source.publish_date,
        binding=source.binding,
        pages=source.pages,
        price=source.price,
        language=source.language,
        set_id=set_id,
        volume_label=volume_label,
        volume_index=volume_index,
        volume_total=volume_total,
        cover_path=None,
        cover_source_url=source.cover_source_url,
        description=source.description,
        author_bio=source.author_bio,
        toc_json=copy_module.deepcopy(source.toc_json),
        ai_summary=source.ai_summary,
        category_id=source.category_id,
        info_status=source.info_status,
        ebook_status=ebook_status,
        key_flag=source.key_flag,
        key_source=source.key_source,
        missing_fields_json=copy_module.deepcopy(source.missing_fields_json or []),
        conflicts_json=copy_module.deepcopy(source.conflicts_json or []),
        candidates_json=copy_module.deepcopy(source.candidates_json or []),
        sources_json=copy_module.deepcopy(source.sources_json or []),
        search_evidence_json=copy_module.deepcopy(source.search_evidence_json or []),
        manual_fields_json=copy_module.deepcopy(source.manual_fields_json or []),
        classification_json=copy_module.deepcopy(source.classification_json or {}),
        auto_filled=source.auto_filled,
        last_fetched_at=source.last_fetched_at,
        created_at=now,
        updated_at=now,
        version=1,
    )
    db.add(new)
    db.flush()
    for link in list(source.contributor_links or []):
        db.add(
            EditionContributor(
                edition_id=new.id,
                contributor_id=link.contributor_id,
                role=link.role,
                sort_order=link.sort_order,
            )
        )
    for link in list(source.tag_links or []):
        db.add(EditionTag(edition_id=new.id, tag_id=link.tag_id))
    db.flush()
    return new


# ---------------------------------------------------------------------------
# 新增分册（扫码重复面板 / 详情）
# ---------------------------------------------------------------------------
def create_volume(
    db: Session,
    user: User,
    source_id: int,
    payload: dict[str, Any],
    *,
    request_id: str | None = None,
) -> dict:
    label = _norm_label(payload.get("volume_label"))
    idx = _norm_int(payload.get("volume_index"), field="volume_index")
    total_in = _norm_int(payload.get("volume_total"), field="volume_total")
    _check_index_total(idx, total_in)
    level_code = (payload.get("shelf_level_code") or "").strip().upper()
    if not level_code:
        raise AppError(422, "VALIDATION_ERROR", "请选择分册入库的目标架层", {"field": "shelf_level_code"})

    settings = get_settings()
    covers_path = Path(settings.covers_path)
    new_cover_rel: str | None = None
    new_edition_id: int | None = None

    with SCAN_LOCK, COPY_LOCK:
        db.expire_all()
        source = db.get(Edition, source_id)
        if source is None:
            raise not_found("书目不存在")
        _guard_source(db, source, action_label="新增分册")
        shelf = db.scalar(select(ShelfLevel).where(ShelfLevel.code == level_code))
        if shelf is None:
            raise AppError(422, "VALIDATION_ERROR", f"架位 {level_code} 不存在", {"field": "shelf_level_code"})

        now = utcnow()
        new_total = total_in if total_in is not None else source.volume_total
        _check_index_total(idx, new_total)
        set_row, set_created = _ensure_set(db, source, total=new_total)
        if source.volume_total is None and new_total is not None:
            source.volume_total = new_total
        source.updated_at = now

        try:
            new = _clone_edition(
                db,
                source,
                volume_label=label,
                volume_index=idx,
                volume_total=new_total,
                set_id=set_row.id,
                now=now,
            )
            new_edition_id = int(new.id)
            new_cover_rel = _clone_cover(source, new_edition_id, covers_path)
            if new_cover_rel:
                new.cover_path = new_cover_rel
                new.cover_source_url = source.cover_source_url
            order = _next_order(db, level_code)
            copy = Copy(
                edition_id=new_edition_id,
                volume_label=label,
                status=COPY_ON_SHELF,
                shelf_level_code=level_code,
                shelf_order=order,
                acquired_at=now,
                created_by=user.id,
                client_uuid=f"vol-{uuid.uuid4().hex}",
                created_at=now,
                updated_at=now,
            )
            db.add(copy)
            db.flush()

            record_audit(
                db,
                user.id,
                "edition.volume_create",
                "edition",
                new_edition_id,
                before={
                    "source": {
                        "id": source.id,
                        "title": source.title,
                        "isbn13": source.isbn13,
                        "volume_label": source.volume_label,
                        "set_id": source.set_id,
                        "copy_count": len(source.copies or []),
                    }
                },
                after={
                    "edition_id": new_edition_id,
                    "title": new.title,
                    "new_title": new.title,
                    "source_edition_id": source.id,
                    "source_title": source.title,
                    "isbn13": new.isbn13,
                    "volume_label": label,
                    "volume_index": idx,
                    "volume_total": new_total,
                    "set_id": set_row.id,
                    "set_name": set_row.name,
                    "set_created": set_created,
                    "copy_id": copy.id,
                    "shelf_level_code": level_code,
                    "shelf_order": order,
                    "cloned_cover": bool(new_cover_rel),
                    "ebooks_copied": 0,
                },
                request_id=request_id,
            )
            db.commit()
        except Exception:
            db.rollback()
            if new_cover_rel:
                try:
                    (covers_path / new_cover_rel).unlink(missing_ok=True)
                except Exception:
                    pass
            raise

        db.expire_all()
        new = db.get(Edition, new_edition_id)
        source = db.get(Edition, source_id)
        copy_row = db.get(Copy, copy.id)
        return {
            "edition": edition_detail(db, new),
            "copy": copy_dict(copy_row),
            "source_edition": edition_detail(db, source),
            "message": f"已新增分册《{new.title}》（{label}）到 {level_code}",
        }


# ---------------------------------------------------------------------------
# 拆分复本为独立分册
# ---------------------------------------------------------------------------
def split_copy(
    db: Session,
    user: User,
    copy_id: int,
    payload: dict[str, Any],
    *,
    request_id: str | None = None,
) -> dict:
    label = _norm_label(payload.get("volume_label"))
    idx = _norm_int(payload.get("volume_index"), field="volume_index")
    total_in = _norm_int(payload.get("volume_total"), field="volume_total")
    _check_index_total(idx, total_in)

    src_label_present = "source_volume_label" in payload
    src_idx_present = "source_volume_index" in payload
    src_total_present = "source_volume_total" in payload
    src_label_in = _norm_label(payload.get("source_volume_label"), field="source_volume_label", required=False) if src_label_present else None
    src_idx_in = _norm_int(payload.get("source_volume_index"), field="source_volume_index") if src_idx_present else None
    src_total_in = _norm_int(payload.get("source_volume_total"), field="source_volume_total") if src_total_present else None

    settings = get_settings()
    covers_path = Path(settings.covers_path)
    new_cover_rel: str | None = None
    new_edition_id: int | None = None

    with SCAN_LOCK, COPY_LOCK:
        db.expire_all()
        copy = db.get(Copy, copy_id)
        if copy is None:
            raise not_found("实体册不存在")
        source_id = int(copy.edition_id)
        source = db.get(Edition, source_id)
        if source is None or source.deleted_at is not None:
            raise not_found("书目不存在")
        _guard_source(db, source, action_label="拆分分册")
        copy_count = int(db.scalar(select(func.count(Copy.id)).where(Copy.edition_id == source.id)) or 0)
        if copy_count < 2:
            raise conflict(
                "SPLIT_LAST_COPY",
                "源书目只剩 1 册实体册，无法再拆分；请保留至少一册在源书目，再给其他分册使用「新增分册」或拆出其他复本",
            )

        now = utcnow()
        # 源书目的分册字段：显式传了才改（传 null 清空）；未传保持原值
        src_index = src_idx_in if src_idx_present else source.volume_index
        src_total = src_total_in if src_total_present else source.volume_total
        if src_index is not None and src_total is not None and src_index > src_total:
            raise AppError(
                422,
                "VALIDATION_ERROR",
                f"当前书目的分册序号（{src_index}）不能大于分册总数（{src_total}）",
                {"field": "source_volume_index"},
            )
        # 新分册总数优先级：新分册显式总数 > 源书目显式总数（含显式清空）> 源书目原总数
        if total_in is not None:
            new_total = total_in
        elif src_total_present:
            new_total = src_total_in
        else:
            new_total = source.volume_total
        _check_index_total(idx, new_total)

        source_changed = False
        if src_label_present:
            source_changed = source_changed or source.volume_label != src_label_in
            source.volume_label = src_label_in
        if src_idx_present:
            source_changed = source_changed or source.volume_index != src_idx_in
            source.volume_index = src_idx_in
        if src_total_present:
            source_changed = source_changed or source.volume_total != src_total_in
            source.volume_total = src_total_in
        # 未显式清空源总数时，若源总数缺失而新分册给了总数，可补齐源总数
        if (not src_total_present) and source.volume_total is None and new_total is not None:
            source.volume_total = new_total
            source_changed = True

        set_row, set_created = _ensure_set(db, source, total=new_total)
        if set_created:
            source_changed = True
        if source_changed:
            source.updated_at = now
        db.flush()

        try:
            new = _clone_edition(
                db,
                source,
                volume_label=label,
                volume_index=idx,
                volume_total=new_total,
                set_id=set_row.id,
                now=now,
            )
            new_edition_id = int(new.id)
            new_cover_rel = _clone_cover(source, new_edition_id, covers_path)
            if new_cover_rel:
                new.cover_path = new_cover_rel
                new.cover_source_url = source.cover_source_url

            old_edition_id = source.id
            copy_before = {
                "id": copy.id,
                "edition_id": old_edition_id,
                "status": copy.status,
                "shelf_level_code": copy.shelf_level_code,
                "shelf_order": copy.shelf_order,
                "last_location_code": copy.last_location_code,
                "sold_at": copy.sold_at.isoformat() if copy.sold_at else None,
                "sold_note": copy.sold_note,
                "volume_label": copy.volume_label,
            }
            copy.edition_id = new_edition_id
            copy.volume_label = label
            copy.updated_at = now
            # 源书目明确填了分册标签时，把源书目下尚未标注的其余实体册同步为该标签，
            # 避免详情里“书目是上册、实体册却是普通本”的错位（已有个性化标签的册不动）。
            if source.volume_label:
                others = list(
                    db.scalars(
                        select(Copy).where(Copy.edition_id == source.id, Copy.id != copy.id)
                    ).all()
                )
                for other in others:
                    if not (other.volume_label or "").strip():
                        other.volume_label = source.volume_label
                        other.updated_at = now
            db.flush()

            record_audit(
                db,
                user.id,
                "edition.split_volume",
                "edition",
                new_edition_id,
                before={
                    "copy": copy_before,
                    "source": {
                        "id": source.id,
                        "title": source.title,
                        "isbn13": source.isbn13,
                        "volume_label": source.volume_label,
                        "volume_index": source.volume_index,
                        "volume_total": source.volume_total,
                        "copy_count": copy_count,
                        "set_id": source.set_id,
                    },
                },
                after={
                    "edition_id": new_edition_id,
                    "title": new.title,
                    "new_title": new.title,
                    "source_edition_id": source.id,
                    "source_title": source.title,
                    "isbn13": new.isbn13,
                    "volume_label": label,
                    "volume_index": idx,
                    "volume_total": new_total,
                    "new_volume_label": label,
                    "new_volume_index": idx,
                    "new_volume_total": new_total,
                    "source_volume_label": source.volume_label,
                    "source_volume_index": source.volume_index,
                    "source_volume_total": source.volume_total,
                    "set_id": set_row.id,
                    "set_name": set_row.name,
                    "set_created": set_created,
                    "copy_id": copy.id,
                    "copy_status": copy.status,
                    "shelf_level_code": copy.shelf_level_code,
                    "shelf_order": copy.shelf_order,
                    "last_location_code": copy.last_location_code,
                    "cloned_cover": bool(new_cover_rel),
                    "ebooks_copied": 0,
                },
                request_id=request_id,
            )
            db.commit()
        except Exception:
            db.rollback()
            if new_cover_rel:
                try:
                    (covers_path / new_cover_rel).unlink(missing_ok=True)
                except Exception:
                    pass
            raise

        db.expire_all()
        new = db.get(Edition, new_edition_id)
        source = db.get(Edition, source_id)
        copy_row = db.get(Copy, copy.id)
        return {
            "edition": edition_detail(db, new),
            "source_edition": edition_detail(db, source),
            "copy": copy_dict(copy_row),
            "message": f"已拆分出分册《{new.title}》（{label}）",
        }
