"""书架 / 层管理：查询、新增/改名/删除书架、追加/删除层（删中间层重编号并同步实体册）。

约束（详见 app/docs/V1.0-补齐-接口与页面契约.md 第 1 节）：
- 书架 code 为单个大写字母 A–Z，全局唯一；层 code 形如 ``{shelf_code}{level_no:02d}``；
- 新增书架默认 3 层，可指定 1–5 层；单书架最多 5 层（MAX_LEVELS）；删除层后至少保留 3 层（MIN_LEVELS）；
- 任一层有在架实体册时禁止删除该层/该书架；
- 删除中间层后，后续层 level_no 与 code 依次前移，并同步 ``copies.shelf_level_code`` 与
  ``scan_sessions.target_level_code``（外键 RESTRICT，事务内使用 SQLite ``defer_foreign_keys``）；
- 所有写操作记录审计（shelf.create / shelf.update / shelf.delete / level.create / level.delete）。
"""
from __future__ import annotations

import re
import threading
from typing import Any

from sqlalchemy import func, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from ..constants import COPY_ON_SHELF
from ..db import utcnow
from ..errors import AppError, conflict, not_found
from ..models import Category, Contributor, Copy, Edition, EditionContributor, ScanSession, Shelf, ShelfLevel, User
from .audit import record_audit
from .level_photo import level_photo_url
from .rules import get_authors
from .serializers import level_label

# 与 copies 服务共享同一把进程内锁：书架/层结构调整与册移动/卖出/上架互斥
SHELF_LOCK = threading.Lock()

MIN_LEVELS = 3
MAX_LEVELS = 5
DEFAULT_LEVELS = 3
_SHELF_CODE_RE = re.compile(r"^[A-Z]$")
_NEG_OFFSET = -100000


# ---------------------------------------------------------------------------
# 基础读取/序列化
# ---------------------------------------------------------------------------
def normalize_shelf_code(code: Any) -> str:
    return str(code or "").strip().upper()


def normalize_level_code(code: Any) -> str:
    return str(code or "").strip().upper()


def _counts_by_level(db: Session) -> dict[str, int]:
    rows = db.execute(
        select(Copy.shelf_level_code, func.count(Copy.id))
        .where(Copy.status == COPY_ON_SHELF, Copy.shelf_level_code.is_not(None))
        .group_by(Copy.shelf_level_code)
    ).all()
    return {code: int(cnt) for code, cnt in rows}


def _shelf_dict(shelf: Shelf, levels: list[ShelfLevel], counts: dict[str, int]) -> dict:
    return {
        "id": shelf.id,
        "code": shelf.code,
        "name": shelf.name,
        "sort_order": shelf.sort_order,
        "levels": [
            {
                "id": lv.id,
                "code": lv.code,
                "level_no": lv.level_no,
                "book_count": counts.get(lv.code, 0),
                "photo_url": level_photo_url(lv),
            }
            for lv in sorted(levels, key=lambda x: (x.level_no, x.id))
        ],
    }


def list_shelves(db: Session) -> dict:
    shelves = list(db.scalars(select(Shelf).order_by(Shelf.sort_order, Shelf.id)).all())
    levels = list(db.scalars(select(ShelfLevel).order_by(ShelfLevel.level_no, ShelfLevel.id)).all())
    counts = _counts_by_level(db)
    items = [_shelf_dict(shelf, [lv for lv in levels if lv.shelf_id == shelf.id], counts) for shelf in shelves]
    return {"items": items}


def _shelf_payload(db: Session, shelf_code: str) -> dict:
    """重新查询并返回书架结构（含层与 book_count）。"""
    db.expire_all()
    shelf = db.scalar(select(Shelf).where(Shelf.code == shelf_code))
    if shelf is None:
        raise not_found("书架不存在")
    levels = list(
        db.scalars(
            select(ShelfLevel).where(ShelfLevel.shelf_id == shelf.id).order_by(ShelfLevel.level_no, ShelfLevel.id)
        ).all()
    )
    return _shelf_dict(shelf, levels, _counts_by_level(db))


def get_shelf_or_404(db: Session, shelf_code: Any) -> Shelf:
    code = normalize_shelf_code(shelf_code)
    shelf = db.scalar(select(Shelf).where(Shelf.code == code))
    if shelf is None:
        raise not_found("书架不存在")
    return shelf


def level_books(db: Session, code: str) -> dict:
    """层位书单（仅 on_shelf，按 shelf_order, id 顺序）。"""
    code = normalize_level_code(code)
    level = db.scalar(select(ShelfLevel).where(ShelfLevel.code == code))
    if level is None:
        raise not_found("架位不存在")
    shelf = db.get(Shelf, level.shelf_id)
    copies = list(
        db.scalars(
            select(Copy)
            .where(Copy.shelf_level_code == level.code, Copy.status == COPY_ON_SHELF)
            .order_by(Copy.shelf_order, Copy.id)
        ).all()
    )
    edition_ids = [c.edition_id for c in copies]
    editions: dict[int, Edition] = {}
    if edition_ids:
        for ed in db.scalars(
            select(Edition)
            .where(Edition.id.in_(edition_ids))
            .options(
                selectinload(Edition.category).selectinload(Category.parent),
                selectinload(Edition.contributor_links).selectinload(EditionContributor.contributor),
            )
        ).all():
            editions[ed.id] = ed
    books = []
    for c in copies:
        ed = editions.get(c.edition_id)
        if ed is None:
            continue
        books.append(
            {
                "copy_id": c.id,
                "shelf_order": c.shelf_order,
                "volume_label": c.volume_label,
                "edition_id": ed.id,
                "title": ed.title,
                "authors": get_authors(ed),
                "edition_statement": ed.edition_statement,
                "cover_url": f"/api/covers/{ed.id}?v={ed.version}&size=thumb" if ed.cover_path else None,
                "info_status": ed.info_status,
            }
        )
    return {
        "code": level.code,
        "shelf_code": shelf.code if shelf else level.code[0],
        "level_no": level.level_no,
        "label": level_label(level.code),
        "book_count": len(books),
        "photo_url": level_photo_url(level),
        "books": books,
    }


# ---------------------------------------------------------------------------
# 书架 CRUD
# ---------------------------------------------------------------------------
def create_shelf(db: Session, user: User, payload: dict, request_id: str | None = None) -> dict:
    actor_id = int(user.id)
    raw_code = str(payload.get("code") or "").strip()
    code = raw_code.upper()
    if not _SHELF_CODE_RE.match(code):
        raise AppError(422, "VALIDATION_ERROR", "书架编号必须是单个大写字母 A–Z", {"field": "code"})

    raw_name = payload.get("name")
    name = str(raw_name).strip() if raw_name is not None else ""
    if not name:
        name = f"{code} 号书架"
    if len(name) > 64:
        raise AppError(422, "VALIDATION_ERROR", "书架名称不能超过 64 个字符", {"field": "name"})

    raw_levels = payload.get("levels")
    if raw_levels is None:
        levels_count = DEFAULT_LEVELS
    else:
        try:
            levels_count = int(raw_levels)
        except Exception:
            raise AppError(422, "VALIDATION_ERROR", "层数必须是 1–5 的整数", {"field": "levels"})
        if not 1 <= levels_count <= MAX_LEVELS:
            raise AppError(422, "VALIDATION_ERROR", f"层数必须在 1–{MAX_LEVELS} 之间", {"field": "levels"})

    with SHELF_LOCK:
        db.rollback()
        existing = db.scalar(select(Shelf).where(Shelf.code == code))
        if existing is not None:
            raise conflict("SHELF_CODE_EXISTS", f"书架 {code} 已存在，请更换编号", {"code": code})
        sort_order = int(db.scalar(select(func.max(Shelf.sort_order))) or 0) + 1
        shelf = Shelf(code=code, name=name, sort_order=sort_order, created_at=utcnow())
        db.add(shelf)
        db.flush()
        created_levels: list[dict] = []
        for level_no in range(1, levels_count + 1):
            lv = ShelfLevel(
                shelf_id=shelf.id,
                level_no=level_no,
                code=f"{code}{level_no:02d}",
                created_at=utcnow(),
            )
            db.add(lv)
            db.flush()
            created_levels.append({"id": lv.id, "code": lv.code, "level_no": lv.level_no})
        record_audit(
            db,
            actor_id,
            "shelf.create",
            "shelf",
            shelf.id,
            after={
                "shelf_id": shelf.id,
                "code": shelf.code,
                "name": shelf.name,
                "sort_order": sort_order,
                "levels": created_levels,
                "title": shelf.name,
            },
            request_id=request_id,
        )
        db.commit()
        return {"shelf": _shelf_payload(db, code)}


def update_shelf(
    db: Session, user: User, shelf_code: str, payload: dict, request_id: str | None = None
) -> dict:
    actor_id = int(user.id)
    code = normalize_shelf_code(shelf_code)
    raw_name = payload.get("name")
    name = str(raw_name).strip() if raw_name is not None else ""
    if not name:
        raise AppError(422, "VALIDATION_ERROR", "书架名称不能为空", {"field": "name"})
    if len(name) > 64:
        raise AppError(422, "VALIDATION_ERROR", "书架名称不能超过 64 个字符", {"field": "name"})

    with SHELF_LOCK:
        db.rollback()
        shelf = db.scalar(select(Shelf).where(Shelf.code == code))
        if shelf is None:
            raise not_found("书架不存在")
        before = {"shelf_id": shelf.id, "code": shelf.code, "name": shelf.name}
        shelf.name = name
        db.flush()
        record_audit(
            db,
            actor_id,
            "shelf.update",
            "shelf",
            shelf.id,
            before=before,
            after={"shelf_id": shelf.id, "code": shelf.code, "name": shelf.name, "title": shelf.name},
            request_id=request_id,
        )
        db.commit()
        return {"shelf": _shelf_payload(db, code)}


def delete_shelf(db: Session, user: User, shelf_code: str, request_id: str | None = None) -> dict:
    actor_id = int(user.id)
    code = normalize_shelf_code(shelf_code)
    with SHELF_LOCK:
        db.rollback()
        shelf = db.scalar(select(Shelf).where(Shelf.code == code))
        if shelf is None:
            raise not_found("书架不存在")
        levels = list(
            db.scalars(
                select(ShelfLevel).where(ShelfLevel.shelf_id == shelf.id).order_by(ShelfLevel.level_no, ShelfLevel.id)
            ).all()
        )
        level_codes = [lv.code for lv in levels]
        refs = 0
        if level_codes:
            refs = int(
                db.scalar(
                    select(func.count(Copy.id)).where(
                        Copy.shelf_level_code.in_(level_codes), Copy.status == COPY_ON_SHELF
                    )
                )
                or 0
            )
        if refs > 0:
            per_level_rows = db.execute(
                select(Copy.shelf_level_code, func.count(Copy.id))
                .where(Copy.shelf_level_code.in_(level_codes), Copy.status == COPY_ON_SHELF)
                .group_by(Copy.shelf_level_code)
            ).all()
            raise conflict(
                "SHELF_NOT_EMPTY",
                f"书架 {code} 仍有 {refs} 本在架实体册，请先移走或卖出后再删除",
                {"code": code, "book_count": refs, "levels": {c: int(n) for c, n in per_level_rows}},
            )
        # 防御：若有非在架实体册仍指向该层（历史脏数据），FK RESTRICT 会阻止删除
        if level_codes:
            any_refs = int(
                db.scalar(select(func.count(Copy.id)).where(Copy.shelf_level_code.in_(level_codes))) or 0
            )
            if any_refs > 0:
                raise conflict(
                    "SHELF_NOT_EMPTY",
                    f"书架 {code} 仍有 {any_refs} 本实体册引用其层位，请先处理",
                    {"code": code, "book_count": any_refs},
                )
        before = {
            "shelf_id": shelf.id,
            "code": shelf.code,
            "name": shelf.name,
            "levels": [{"id": lv.id, "code": lv.code, "level_no": lv.level_no} for lv in levels],
        }
        try:
            if level_codes:
                db.execute(
                    update(ScanSession)
                    .where(ScanSession.target_level_code.in_(level_codes))
                    .values(target_level_code=None)
                )
            # ORM cascade 会级联删除层（外键已在上方解除引用）
            db.delete(shelf)
            db.flush()
            record_audit(
                db,
                actor_id,
                "shelf.delete",
                "shelf",
                shelf.id,
                before=before,
                after={
                    "shelf_id": shelf.id,
                    "code": code,
                    "name": before["name"],
                    "deleted_levels": level_codes,
                    "title": before["name"],
                },
                request_id=request_id,
            )
            db.commit()
        except IntegrityError:
            db.rollback()
            raise conflict("STATE_CONFLICT", "书架数据已变化，请刷新后重试", {"code": code})
        return {"ok": True, "deleted_levels": level_codes}


def add_level(db: Session, user: User, shelf_code: str, request_id: str | None = None) -> dict:
    actor_id = int(user.id)
    code = normalize_shelf_code(shelf_code)
    with SHELF_LOCK:
        db.rollback()
        shelf = db.scalar(select(Shelf).where(Shelf.code == code))
        if shelf is None:
            raise not_found("书架不存在")
        levels = list(
            db.scalars(
                select(ShelfLevel).where(ShelfLevel.shelf_id == shelf.id).order_by(ShelfLevel.level_no, ShelfLevel.id)
            ).all()
        )
        if len(levels) >= MAX_LEVELS:
            raise conflict(
                "MAX_LEVELS",
                f"单书架最多 {MAX_LEVELS} 层，{code} 架已满",
                {"code": code, "max_levels": MAX_LEVELS, "current_levels": len(levels)},
            )
        next_no = max((lv.level_no for lv in levels), default=0) + 1
        if next_no > MAX_LEVELS:
            raise conflict(
                "MAX_LEVELS",
                f"单书架最多 {MAX_LEVELS} 层，{code} 架已满",
                {"code": code, "max_levels": MAX_LEVELS, "current_levels": len(levels)},
            )
        new_code = f"{code}{next_no:02d}"
        if db.scalar(select(ShelfLevel).where(ShelfLevel.code == new_code)) is not None:
            raise conflict("STATE_CONFLICT", f"层位 {new_code} 已存在，请刷新后重试", {"code": new_code})
        try:
            lv = ShelfLevel(shelf_id=shelf.id, level_no=next_no, code=new_code, created_at=utcnow())
            db.add(lv)
            db.flush()
            record_audit(
                db,
                actor_id,
                "level.create",
                "shelf_level",
                lv.id,
                after={
                    "shelf_id": shelf.id,
                    "shelf_code": code,
                    "level_id": lv.id,
                    "level_no": lv.level_no,
                    "code": lv.code,
                    "title": f"{code} 架第 {next_no} 层",
                },
                request_id=request_id,
            )
            db.commit()
        except IntegrityError:
            db.rollback()
            raise conflict("STATE_CONFLICT", "层位数据已变化，请刷新后重试", {"code": new_code})
        return {"shelf": _shelf_payload(db, code)}


def delete_level(
    db: Session, user: User, shelf_code: str, level_code: str, request_id: str | None = None
) -> dict:
    actor_id = int(user.id)
    code = normalize_shelf_code(shelf_code)
    lv_code = normalize_level_code(level_code)
    with SHELF_LOCK:
        db.rollback()
        shelf = db.scalar(select(Shelf).where(Shelf.code == code))
        if shelf is None:
            raise not_found("书架不存在")
        levels = list(
            db.scalars(
                select(ShelfLevel).where(ShelfLevel.shelf_id == shelf.id).order_by(ShelfLevel.level_no, ShelfLevel.id)
            ).all()
        )
        target = next((lv for lv in levels if lv.code == lv_code), None)
        if target is None:
            raise not_found("架层不存在")

        on_shelf = int(
            db.scalar(
                select(func.count(Copy.id)).where(
                    Copy.shelf_level_code == target.code, Copy.status == COPY_ON_SHELF
                )
            )
            or 0
        )
        if on_shelf > 0:
            raise conflict(
                "LEVEL_NOT_EMPTY",
                f"层位 {target.code} 仍有 {on_shelf} 本在架实体册，请先移走或卖出后再删除",
                {"level_code": target.code, "book_count": on_shelf},
            )
        any_refs = int(
            db.scalar(select(func.count(Copy.id)).where(Copy.shelf_level_code == target.code)) or 0
        )
        if any_refs > 0:
            raise conflict(
                "LEVEL_NOT_EMPTY",
                f"层位 {target.code} 仍有 {any_refs} 本实体册引用，请先处理",
                {"level_code": target.code, "book_count": any_refs},
            )
        if len(levels) <= MIN_LEVELS:
            raise conflict(
                "MIN_LEVELS",
                f"每个书架至少保留 {MIN_LEVELS} 层，{code} 架不能再删除层位",
                {"code": code, "min_levels": MIN_LEVELS, "current_levels": len(levels)},
            )

        after_levels = sorted(
            [lv for lv in levels if lv.level_no > target.level_no], key=lambda x: (x.level_no, x.id)
        )
        mapping: list[dict] = []
        for lv in after_levels:
            new_no = lv.level_no - 1
            mapping.append(
                {
                    "level_id": lv.id,
                    "from_level_no": lv.level_no,
                    "to_level_no": new_no,
                    "from_code": lv.code,
                    "to_code": f"{code}{new_no:02d}",
                }
            )
        before = {
            "shelf_id": shelf.id,
            "shelf_code": code,
            "level_id": target.id,
            "code": target.code,
            "level_no": target.level_no,
            "title": f"{code} 架第 {target.level_no} 层",
        }
        updated_copies = 0
        updated_sessions = 0
        try:
            # 先删除空层，再将后续层依次前移（升序更新不会撞唯一索引）；
            # 父表 code 与子表 shelf_level_code 同时变化，用 SQLite defer_foreign_keys 延迟到 commit 校验。
            db.execute(text("PRAGMA defer_foreign_keys=ON"))
            db.execute(
                update(ScanSession)
                .where(ScanSession.target_level_code == target.code)
                .values(target_level_code=None)
            )
            db.delete(target)
            db.flush()
            for item in mapping:
                res_c = db.execute(
                    update(Copy)
                    .where(Copy.shelf_level_code == item["from_code"])
                    .values(shelf_level_code=item["to_code"])
                )
                updated_copies += int(res_c.rowcount or 0)
                res_s = db.execute(
                    update(ScanSession)
                    .where(ScanSession.target_level_code == item["from_code"])
                    .values(target_level_code=item["to_code"])
                )
                updated_sessions += int(res_s.rowcount or 0)
                db.execute(
                    update(ShelfLevel)
                    .where(ShelfLevel.id == item["level_id"])
                    .values(level_no=item["to_level_no"], code=item["to_code"])
                )
            db.flush()
            record_audit(
                db,
                actor_id,
                "level.delete",
                "shelf_level",
                target.id,
                before=before,
                after={
                    "shelf_id": shelf.id,
                    "shelf_code": code,
                    "level_id": target.id,
                    "code": target.code,
                    "level_no": target.level_no,
                    "renumbered": mapping,
                    "updated_copies": updated_copies,
                    "updated_scan_sessions": updated_sessions,
                    "title": f"{code} 架第 {target.level_no} 层",
                },
                request_id=request_id,
            )
            db.commit()
        except IntegrityError:
            db.rollback()
            raise conflict("STATE_CONFLICT", "架层数据已变化，请刷新后重试", {"code": code, "level_code": lv_code})
        return {"shelf": _shelf_payload(db, code)}
