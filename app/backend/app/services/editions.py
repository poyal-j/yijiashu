"""书目检索、详情、人工编辑、重新获取、重点标记与封面。"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from sqlalchemy import delete, exists, func, or_, select
from sqlalchemy.orm import Session, selectinload

from ..config import get_settings
from ..constants import (
    COPY_ON_SHELF,
    COPY_SOLD,
    COPY_UNCOLLECTED,
    INFO_COMPLETE,
    INFO_NEEDS_REVIEW,
    INFO_NOT_FOUND,
    INFO_PENDING,
    INFO_QUERYING,
    JOB_QUEUED,
    JOB_RUNNING,
)
from ..db import utcnow
from ..errors import AppError, conflict, not_found
from ..models import (
    BookSet,
    Category,
    Contributor,
    Copy,
    Edition,
    EditionContributor,
    EditionTag,
    Job,
    LookupResult,
    P0Sample,
    ShelfLevel,
    Tag,
    User,
)
from .audit import record_audit
from .budget import (
    active_job_for_edition,
    enqueue_lookup_job,
    get_ai_settings,
    latest_job_for_edition,
)
from .cover import CoverFetchError, save_manual_cover
from .isbn import is_serial_barcode
from .p0 import mark_manual_edit_on_samples, reset_samples_for_refresh, snapshot_linked_samples
from .rules import (
    authors_from_list,
    compute_missing_fields,
    core_missing_fields,
    get_authors,
    normalize_tags,
    sanitize_toc,
)
from .serializers import book_list_item, copy_dict, edition_detail, job_dict

_ISBN_SEP = re.compile(r"[\s\-]+")


# ---------------------------------------------------------------------------
# 列表与搜索
# ---------------------------------------------------------------------------
def _resolve_category_ids(db: Session, l1_name: str) -> list[int]:
    root = db.scalar(
        select(Category).where(Category.name == l1_name, Category.parent_id.is_(None))
    )
    if root is None:
        return []
    children = db.scalars(select(Category.id).where(Category.parent_id == root.id)).all()
    return [root.id, *list(children)]


def _rank_item(item: dict, q: str) -> int:
    if not q:
        return 0
    q_lower = q.strip().lower()
    digits = _ISBN_SEP.sub("", q)
    title = (item.get("title") or "").lower()
    if digits and item.get("isbn13") == digits:
        return 0
    if title and title == q_lower:
        return 1
    if title and title.startswith(q_lower):
        return 2
    if q_lower and q_lower in title:
        return 3
    if digits and item.get("isbn13") and digits in item["isbn13"]:
        return 3
    return 4


def list_editions(db: Session, params: dict) -> dict:
    q = (params.get("q") or "").strip()
    filter_key = (params.get("filter") or "all").strip()
    status_filter = {s.strip() for s in (params.get("status") or "").split(",") if s.strip()}
    category_l1 = (params.get("category_l1") or "").strip()
    shelf = (params.get("shelf") or "").strip().upper()
    key_flag = params.get("key_flag")
    has_ebook = params.get("has_ebook")

    try:
        page = max(1, int(params.get("page") or 1))
    except Exception:
        page = 1
    try:
        page_size = int(params.get("page_size") or 50)
    except Exception:
        page_size = 50
    page_size = min(max(page_size, 1), 100)

    query = (
        select(Edition)
        .where(Edition.deleted_at.is_(None))
        .options(
            selectinload(Edition.category).selectinload(Category.parent),
            selectinload(Edition.contributor_links).selectinload(EditionContributor.contributor),
            selectinload(Edition.tag_links).selectinload(EditionTag.tag),
            selectinload(Edition.copies),
        )
    )

    if q:
        q_lower = q.lower()
        pat = f"%{q_lower}%"
        digits = _ISBN_SEP.sub("", q)
        conds = [
            func.lower(func.coalesce(Edition.title, "")).like(pat),
            func.lower(func.coalesce(Edition.subtitle, "")).like(pat),
            func.lower(func.coalesce(Edition.original_title, "")).like(pat),
            func.lower(func.coalesce(Edition.publisher, "")).like(pat),
        ]
        if digits:
            conds.extend(
                [
                    Edition.isbn13.like(f"%{digits}%"),
                    Edition.isbn10.like(f"%{digits}%"),
                    func.coalesce(Edition.raw_isbn, "").like(f"%{digits}%"),
                ]
            )
        conds.append(
            exists(
                select(1)
                .select_from(EditionContributor)
                .join(Contributor, EditionContributor.contributor_id == Contributor.id)
                .where(
                    EditionContributor.edition_id == Edition.id,
                    func.lower(Contributor.name).like(pat),
                )
            )
        )
        conds.append(
            exists(
                select(1)
                .select_from(EditionTag)
                .join(Tag, EditionTag.tag_id == Tag.id)
                .where(EditionTag.edition_id == Edition.id, func.lower(Tag.name).like(pat))
            )
        )
        parent_id_subq = select(Category.parent_id).where(Category.id == Edition.category_id).scalar_subquery()
        conds.append(
            exists(
                select(1)
                .select_from(Category)
                .where(
                    or_(Category.id == Edition.category_id, Category.id == parent_id_subq),
                    func.lower(Category.name).like(pat),
                )
            )
        )
        query = query.where(or_(*conds))

    if category_l1:
        ids = _resolve_category_ids(db, category_l1)
        if not ids:
            return {"items": [], "total": 0, "page": page, "page_size": page_size}
        query = query.where(Edition.category_id.in_(ids))

    if key_flag is not None:
        query = query.where(Edition.key_flag.is_(bool(key_flag)))
    if has_ebook is not None:
        if bool(has_ebook):
            query = query.where(Edition.ebook_status == "have")
        else:
            query = query.where(Edition.ebook_status != "have")

    editions = list(db.scalars(query.order_by(Edition.updated_at.desc(), Edition.id.desc()).limit(3000)).all())

    matched: list[tuple[Edition, dict]] = []
    for ed in editions:
        item = book_list_item(ed)
        if filter_key == "on_shelf" and item["on_shelf_count"] <= 0:
            continue
        if filter_key == "sold" and item["status_summary"] != "sold":
            continue
        if filter_key == "uncollected" and item["status_summary"] != "uncollected":
            continue
        if filter_key == "key" and not item["key_flag"]:
            continue
        if filter_key == "ebook" and ed.ebook_status != "have":
            continue
        if status_filter and item["status_summary"] not in status_filter:
            continue
        if shelf:
            if not any(
                c.status == COPY_ON_SHELF and (c.shelf_level_code or "").upper().startswith(shelf)
                for c in (ed.copies or [])
            ):
                continue
        matched.append((ed, item))

    def sort_key(pair: tuple[Edition, dict]):
        ed, item = pair
        ts = ed.updated_at
        if ts is not None and ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        epoch = ts.timestamp() if ts is not None else 0.0
        return (_rank_item(item, q), 0 if item["on_shelf_count"] > 0 else 1, -epoch, -ed.id)

    matched.sort(key=sort_key)
    total = len(matched)
    start = (page - 1) * page_size
    items = [item for _, item in matched[start : start + page_size]]
    return {"items": items, "total": total, "page": page, "page_size": page_size}


# ---------------------------------------------------------------------------
# 详情与封面
# ---------------------------------------------------------------------------
def get_edition_or_404(db: Session, edition_id: int) -> Edition:
    ed = db.get(Edition, edition_id)
    if ed is None or ed.deleted_at is not None:
        raise not_found("书目不存在")
    return ed


def get_detail(db: Session, edition_id: int, *, include_p0: bool = True) -> dict:
    ed = get_edition_or_404(db, edition_id)
    return edition_detail(db, ed, include_p0=include_p0)


def get_cover_path(db: Session, edition_id: int) -> tuple[Path, str] | None:
    ed = db.get(Edition, edition_id)
    if ed is None or not ed.cover_path:
        return None
    settings = get_settings()
    filename = Path(ed.cover_path).name
    path = settings.covers_path / filename
    if not path.is_file():
        return None
    suffix = path.suffix.lower()
    media = "image/jpeg"
    if suffix in (".png",):
        media = "image/png"
    elif suffix in (".webp",):
        media = "image/webp"
    return path, media


def _remove_cover_file(cover_path: str | None, *, keep: str | None = None) -> None:
    """删除不再使用的封面文件（仅限 covers 目录内，按 basename 处理）；失败不影响主流程。"""
    if not cover_path:
        return
    filename = Path(cover_path).name
    if not filename or (keep and filename == keep):
        return
    try:
        root = get_settings().covers_path.resolve()
        target = (root / filename).resolve()
        if target.parent == root and target.is_file():
            target.unlink()
        # 同步清理该封面的缩略图缓存（不影响其他封面）
        thumbs = root / "thumbs"
        if thumbs.is_dir():
            for thumb in thumbs.glob(f"{Path(filename).stem}_*.jpg"):
                try:
                    thumb.unlink()
                except Exception:
                    pass
    except Exception:
        pass


def upload_edition_cover(
    db: Session,
    user: User,
    edition_id: int,
    data: bytes,
    request_id: str | None = None,
) -> dict:
    """用户上传/拍摄替换封面：校验图片、保存为 JPEG、记录 manual 来源并版本 +1。"""
    edition = get_edition_or_404(db, edition_id)
    settings = get_settings()
    try:
        filename = save_manual_cover(
            data,
            edition_id=edition.id,
            covers_path=settings.covers_path,
            max_bytes=int(getattr(settings, "cover_upload_max_bytes", 12 * 1024 * 1024)),
        )
    except CoverFetchError as exc:
        code = "COVER_TOO_LARGE" if exc.code in ("too_large", "image_too_large") else "INVALID_COVER_IMAGE"
        raise AppError(422, code, exc.message or "图片校验失败，请换一张图片", {"reason": exc.code}) from exc
    old_path = edition.cover_path
    old_source = edition.cover_source_url
    old_version = edition.version
    edition.cover_path = filename
    edition.cover_source_url = "manual"
    edition.version += 1
    edition.updated_at = utcnow()
    db.flush()
    record_audit(
        db,
        user.id,
        "edition.cover.upload",
        "edition",
        edition.id,
        before={"cover_path": old_path, "cover_source_url": old_source, "version": old_version},
        after={"cover_path": filename, "cover_source_url": "manual", "version": edition.version},
        request_id=request_id,
    )
    db.commit()
    _remove_cover_file(old_path, keep=filename)
    return edition_detail(db, db.get(Edition, edition_id))


def remove_edition_cover(
    db: Session,
    user: User,
    edition_id: int,
    request_id: str | None = None,
) -> dict:
    """移除当前封面（回退文字封面）；之后重新获取资料时仍可能自动抓取。"""
    edition = get_edition_or_404(db, edition_id)
    if edition.cover_path is None and edition.cover_source_url is None:
        return edition_detail(db, edition)
    old_path = edition.cover_path
    old_source = edition.cover_source_url
    old_version = edition.version
    edition.cover_path = None
    edition.cover_source_url = None
    edition.version += 1
    edition.updated_at = utcnow()
    db.flush()
    record_audit(
        db,
        user.id,
        "edition.cover.remove",
        "edition",
        edition.id,
        before={"cover_path": old_path, "cover_source_url": old_source, "version": old_version},
        after={"cover_path": None, "cover_source_url": None, "version": edition.version},
        request_id=request_id,
    )
    db.commit()
    _remove_cover_file(old_path)
    return edition_detail(db, db.get(Edition, edition_id))


# ---------------------------------------------------------------------------
# 分类、标签、作者编辑
# ---------------------------------------------------------------------------
def _resolve_category(db: Session, l1: str | None, l2: str | None) -> int | None:
    if not l1:
        return None
    root = db.scalar(select(Category).where(Category.name == l1.strip(), Category.parent_id.is_(None)))
    if root is None:
        raise AppError(422, "VALIDATION_ERROR", f"一级分类“{l1}”不存在", {"category_l1": l1})
    if l2:
        child = db.scalar(
            select(Category).where(Category.name == l2.strip(), Category.parent_id == root.id)
        )
        if child is None:
            raise AppError(
                422,
                "VALIDATION_ERROR",
                f"二级分类“{l2}”不属于“{l1}”",
                {"category_l1": l1, "category_l2": l2},
            )
        return child.id
    return root.id


def _set_authors(db: Session, edition: Edition, authors_input: list[dict]) -> None:
    authors = authors_from_list(authors_input)
    db.execute(delete(EditionContributor).where(EditionContributor.edition_id == edition.id))
    db.flush()
    for idx, (name, role) in enumerate(authors):
        normalized = name.strip().lower()
        contributor = db.scalar(select(Contributor).where(Contributor.normalized_name == normalized))
        if contributor is None:
            contributor = Contributor(name=name, normalized_name=normalized)
            db.add(contributor)
            db.flush()
        db.add(
            EditionContributor(
                edition_id=edition.id,
                contributor_id=contributor.id,
                role=role[:16],
                sort_order=idx,
            )
        )
    db.flush()


def _set_tags(db: Session, edition: Edition, tags_input: list[str], *, source: str = "manual") -> list[str]:
    names = normalize_tags(tags_input)
    db.execute(delete(EditionTag).where(EditionTag.edition_id == edition.id))
    db.flush()
    for name in names:
        tag = db.scalar(select(Tag).where(Tag.name == name))
        if tag is None:
            tag = Tag(name=name, confirmed=(source == "manual"), source=source)
            db.add(tag)
            db.flush()
        else:
            if source == "manual":
                tag.confirmed = True
                tag.source = "manual"
        db.add(EditionTag(edition_id=edition.id, tag_id=tag.id))
    db.flush()
    return names


def _set_set_name(db: Session, edition: Edition, set_name: str | None) -> None:
    if not set_name:
        edition.set_id = None
        return
    name = set_name.strip()
    book_set = db.scalar(select(BookSet).where(BookSet.name == name))
    if book_set is None:
        book_set = BookSet(name=name)
        db.add(book_set)
        db.flush()
    edition.set_id = book_set.id


def _derive_status_after_manual(edition: Edition) -> str:
    if edition.conflicts_json:
        return INFO_NEEDS_REVIEW
    authors = get_authors(edition)
    if core_missing_fields(edition, authors):
        return INFO_PENDING
    return INFO_COMPLETE


def _update_missing(edition: Edition) -> None:
    edition.missing_fields_json = compute_missing_fields(edition)


# ---------------------------------------------------------------------------
# 人工编辑
# ---------------------------------------------------------------------------
_SCALAR_FIELDS = [
    "title",
    "subtitle",
    "original_title",
    "edition_statement",
    "publisher",
    "publish_date",
    "binding",
    "pages",
    "price",
    "language",
    "volume_label",
    "volume_index",
    "volume_total",
    "description",
    "author_bio",
]


def patch_edition(
    db: Session, user: User, edition_id: int, payload: dict, request_id: str | None = None
) -> dict:
    edition = get_edition_or_404(db, edition_id)
    if payload.get("version") is not None and int(payload["version"]) != edition.version:
        raise conflict(
            "VERSION_CONFLICT",
            "书目资料已被其他成员修改，请刷新后重试",
            {"current_version": edition.version, "updated_at": edition.updated_at},
        )

    before = {
        "title": edition.title,
        "publisher": edition.publisher,
        "edition_statement": edition.edition_statement,
        "info_status": edition.info_status,
        "version": edition.version,
    }

    # 编辑前先固定 P0 自动口径快照（终态任务）
    snapshot_linked_samples(db, edition.id)

    fields_set = set(payload.keys()) - {"version", "_fields_set"}
    edited_fields: list[str] = []
    manual = list(edition.manual_fields_json or [])

    for field in _SCALAR_FIELDS:
        if field in fields_set:
            value = payload.get(field)
            if isinstance(value, str):
                value = value.strip()
                if value == "":
                    value = None
            if field in ("volume_index", "volume_total") and value is not None:
                try:
                    value = int(value)
                except Exception:
                    raise AppError(422, "VALIDATION_ERROR", f"{field} 必须是整数")
            setattr(edition, field, value)
            edited_fields.append(field)

    if "set_name" in fields_set:
        _set_set_name(db, edition, payload.get("set_name"))
        edited_fields.append("set_name")

    if "authors" in fields_set:
        authors_input = payload.get("authors") or []
        _set_authors(db, edition, authors_input)
        edited_fields.append("authors")

    if "toc" in fields_set:
        toc = sanitize_toc(payload.get("toc"))
        edition.toc_json = toc
        edited_fields.append("toc")

    if "category_l1" in fields_set or "category_l2" in fields_set:
        l1 = payload.get("category_l1") if "category_l1" in fields_set else None
        l2 = payload.get("category_l2") if "category_l2" in fields_set else None
        if "category_l1" not in fields_set and edition.category is not None:
            # 只改二级分类时，沿用当前一级
            if edition.category.parent is not None:
                l1 = edition.category.parent.name
            else:
                l1 = edition.category.name
        edition.category_id = _resolve_category(db, l1, l2)
        edited_fields.extend(["category_l1", "category_l2"])

    if "tags" in fields_set:
        _set_tags(db, edition, payload.get("tags") or [], source="manual")
        edited_fields.append("tags")

    # 人工修改冲突字段后，移除对应冲突
    removed_conflicts = []
    if edition.conflicts_json and edited_fields:
        stay = []
        edited_set = set(edited_fields)
        for c in edition.conflicts_json:
            if isinstance(c, dict) and c.get("field") in edited_set:
                removed_conflicts.append(c)
            else:
                stay.append(c)
        edition.conflicts_json = stay

    for f in edited_fields:
        if f not in manual:
            manual.append(f)
    edition.manual_fields_json = manual

    _update_missing(edition)
    edition.info_status = _derive_status_after_manual(edition)
    edition.version += 1
    edition.updated_at = utcnow()
    db.flush()
    mark_manual_edit_on_samples(db, edition.id)
    record_audit(
        db,
        user.id,
        "edition.edit",
        "edition",
        edition.id,
        before=before,
        after={"edited_fields": edited_fields, "info_status": edition.info_status, "version": edition.version},
        request_id=request_id,
    )
    db.commit()
    return edition_detail(db, db.get(Edition, edition_id))


# ---------------------------------------------------------------------------
# 无 ISBN 图书手动入库
# ---------------------------------------------------------------------------
_MANUAL_TEXT_FIELDS = (
    "subtitle",
    "original_title",
    "edition_statement",
    "publisher",
    "publish_date",
    "binding",
    "pages",
    "price",
    "language",
    "description",
    "author_bio",
)


def create_manual_edition(
    db: Session,
    user: User,
    payload: dict,
    request_id: str | None = None,
) -> dict:
    """创建无 ISBN 图书 + 在架实体册（追加到所选架层最右侧），不创建查询任务。

    与扫码入库共用书目/实体册模型；isbn13 保持 NULL，不伪造 ISBN。
    书名必填；其余核心字段按实际填写，缺项会体现在“待补充”，后续可在图书详情继续完善。
    """
    client_uuid = (payload.get("client_uuid") or "").strip() or None
    if client_uuid:
        existing_copy = db.scalar(select(Copy).where(Copy.client_uuid == client_uuid))
        if existing_copy is not None and existing_copy.edition_id:
            existing_edition = db.get(Edition, existing_copy.edition_id)
            if existing_edition is not None:
                return {
                    "edition": edition_detail(db, existing_edition),
                    "copy": copy_dict(existing_copy),
                    "duplicate": True,
                }

    title = (payload.get("title") or "").strip()
    if not title:
        raise AppError(422, "VALIDATION_ERROR", "书名不能为空", {"field": "title"})
    level_code = (payload.get("shelf_level_code") or "").strip().upper() or None
    if level_code:
        level = db.scalar(select(ShelfLevel).where(ShelfLevel.code == level_code))
        if level is None:
            raise AppError(422, "VALIDATION_ERROR", f"架位 {level_code} 不存在", {"field": "shelf_level_code"})

    edition = Edition(
        isbn13=None,
        isbn10=None,
        raw_isbn=None,
        title=title,
        language="zh-CN",
        info_status=INFO_PENDING,
        auto_filled=False,
    )
    db.add(edition)
    db.flush()

    manual: list[str] = ["title"]
    for field in _MANUAL_TEXT_FIELDS:
        if field not in payload:
            continue
        value = payload.get(field)
        if isinstance(value, str):
            value = value.strip()
        if value in (None, ""):
            # language 未填写时保留默认 zh-CN
            if field == "language":
                edition.language = "zh-CN"
            else:
                setattr(edition, field, None)
            continue
        setattr(edition, field, value)
        if field not in manual:
            manual.append(field)
    if "language" not in manual:
        edition.language = "zh-CN"

    authors_input = payload.get("authors") or []
    if authors_input:
        _set_authors(db, edition, authors_input)
        if get_authors(edition):
            manual.append("authors")

    toc = sanitize_toc(payload.get("toc"))
    if toc:
        edition.toc_json = toc
        manual.append("toc")

    category_l1 = (payload.get("category_l1") or "").strip() or None
    category_l2 = (payload.get("category_l2") or "").strip() or None
    if category_l1:
        edition.category_id = _resolve_category(db, category_l1, category_l2)
        manual.append("category_l1")
        if category_l2:
            manual.append("category_l2")

    tags = payload.get("tags") or []
    if tags:
        names = _set_tags(db, edition, tags, source="manual")
        if names:
            manual.append("tags")

    edition.manual_fields_json = sorted(set(manual))
    _update_missing(edition)
    edition.info_status = _derive_status_after_manual(edition)
    edition.version = 1

    order: int | None = None
    copy: Copy | None = None
    if level_code:
        max_order = db.scalar(
            select(func.max(Copy.shelf_order)).where(
                Copy.shelf_level_code == level_code, Copy.status == COPY_ON_SHELF
            )
        )
        order = int(max_order or 0) + 1
        copy = Copy(
            edition_id=edition.id,
            status=COPY_ON_SHELF,
            shelf_level_code=level_code,
            shelf_order=order,
            acquired_at=utcnow(),
            created_by=user.id,
            client_uuid=client_uuid or f"manual-{uuid4().hex}",
        )
        db.add(copy)
        db.flush()

    record_audit(
        db,
        user.id,
        "edition.manual_create",
        "edition",
        edition.id,
        after={
            "manual": True,
            "isbn13": None,
            "title": edition.title,
            "shelf_level_code": level_code,
            "shelf_order": order,
            "copy_id": copy.id if copy is not None else None,
            "uncollected": copy is None,
            "manual_fields": edition.manual_fields_json,
            "info_status": edition.info_status,
        },
        request_id=request_id,
    )
    db.commit()
    return {
        "edition": edition_detail(db, db.get(Edition, edition.id)),
        "copy": copy_dict(copy) if copy is not None else None,
        "duplicate": False,
    }


# ---------------------------------------------------------------------------
# 重点标记
# ---------------------------------------------------------------------------
def set_key_flag(
    db: Session, user: User, edition_id: int, key_flag: bool, request_id: str | None = None
) -> dict:
    edition = get_edition_or_404(db, edition_id)
    before = {"key_flag": edition.key_flag, "key_source": edition.key_source}
    edition.key_flag = bool(key_flag)
    edition.key_source = "manual" if key_flag else None
    edition.version += 1
    edition.updated_at = utcnow()
    db.flush()
    record_audit(
        db,
        user.id,
        "edition.key",
        "edition",
        edition.id,
        before=before,
        after={"key_flag": edition.key_flag, "key_source": edition.key_source},
        request_id=request_id,
    )
    db.commit()
    return edition_detail(db, db.get(Edition, edition_id))


# ---------------------------------------------------------------------------
# 重新获取资料
# ---------------------------------------------------------------------------
def refresh_edition(
    db: Session, user: User, edition_id: int, request_id: str | None = None
) -> dict:
    edition = get_edition_or_404(db, edition_id)
    if not edition.isbn13:
        raise AppError(
            422,
            "NO_ISBN",
            "无 ISBN 图书不支持联网查询，请直接编辑资料补充（可上传/拍摄封面）",
            {"edition_id": edition.id},
        )
    if is_serial_barcode(edition.isbn13):
        raise AppError(
            422,
            "SERIAL_NO_LOOKUP",
            "期刊/杂志条码（977 开头）不支持自动联网查询，请直接编辑资料补充刊名、期号、封面等信息",
            {"edition_id": edition.id, "isbn13": edition.isbn13},
        )
    existing = active_job_for_edition(db, edition.id)
    if existing is not None:
        return {"job": job_dict(existing), "edition": edition_detail(db, edition)}

    job, created, budget_paused = enqueue_lookup_job(db, edition, created_by=user.id)
    if budget_paused or job is None:
        raise conflict(
            "BUDGET_EXHAUSTED",
            "首次建库预算已用完，请在“我的 → AI 服务与用量”中提高预算后重试",
            {"first_build_budget_cny": get_ai_settings(db)["first_build_budget_cny"]},
        )

    if created:
        # 没有事实数据的记录重新进入“查询中”；已有数据的刷新保留旧状态，由 active_job 提示
        if not edition.title and not edition.publisher:
            edition.info_status = INFO_QUERYING
            edition.missing_fields_json = compute_missing_fields(edition)
            edition.version += 1
        reset_samples_for_refresh(db, edition.id, job.id)
        record_audit(
            db,
            user.id,
            "edition.refresh",
            "edition",
            edition.id,
            after={"job_id": job.id, "lookup_mode": (job.payload_json or {}).get("mode")},
            request_id=request_id,
        )
        db.commit()
    return {"job": job_dict(job), "edition": edition_detail(db, edition)}


# ---------------------------------------------------------------------------
# 统计
# ---------------------------------------------------------------------------
def stats_overview(db: Session) -> dict:
    total_editions = db.scalar(select(func.count(Edition.id)).where(Edition.deleted_at.is_(None))) or 0
    total_copies = db.scalar(select(func.count(Copy.id))) or 0
    on_shelf = db.scalar(select(func.count(Copy.id)).where(Copy.status == COPY_ON_SHELF)) or 0
    key_editions = (
        db.scalar(select(func.count(Edition.id)).where(Edition.deleted_at.is_(None), Edition.key_flag.is_(True)))
        or 0
    )
    ebook_editions = (
        db.scalar(
            select(func.count(Edition.id)).where(
                Edition.deleted_at.is_(None), Edition.ebook_status == "have"
            )
        )
        or 0
    )
    return {
        "on_shelf_copies": int(on_shelf),
        "key_editions": int(key_editions),
        "ebook_editions": int(ebook_editions),
        "total_editions": int(total_editions),
        "total_copies": int(total_copies),
    }
