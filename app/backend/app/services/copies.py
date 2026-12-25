"""实体册操作：移动位置、层内排序、卖出、重新上架、分册标签（V1.0 补齐）。

要点（详见 app/docs/V1.0-补齐-接口与页面契约.md 第 2 节）：
- 所有写操作在共享锁内重新读取状态（先结束旧读事务，避免 SQLite 快照读到并发前的旧状态），
  状态不符统一返回 409 ``STATE_CONFLICT``；
- 层内序号始终保持连续 1..N：重排/移动通过在事务内先写负序、再写正序两步完成，避免撞
  ``uq_copies_on_shelf_order`` 唯一索引；失败回滚；
- 审计 action：copy.move / copy.reorder / copy.sell / copy.reshelve / copy.edit，
  after_json 均含 edition_id、title 与位置/状态摘要，供 /api/history 与书目历史查询。
"""
from __future__ import annotations

from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..constants import COPY_ON_SHELF, COPY_PENDING_LOCATION, COPY_SOLD
from ..db import utcnow
from ..errors import AppError, conflict, not_found
from ..models import Copy, Edition, ShelfLevel, User
from .audit import record_audit
from .serializers import copy_dict, edition_detail
from .shelves import SHELF_LOCK, level_books, normalize_level_code

COPY_LOCK = SHELF_LOCK
_NEG_OFFSET = -100000
MAX_NOTE_LEN = 500
MAX_VOLUME_LABEL_LEN = 64


# ---------------------------------------------------------------------------
# 内部工具
# ---------------------------------------------------------------------------
def _copy_or_404(db: Session, copy_id: int) -> Copy:
    copy = db.get(Copy, copy_id)
    if copy is None:
        raise not_found("实体册不存在")
    return copy


def _edition_or_404(db: Session, copy: Copy) -> Edition:
    edition = db.get(Edition, copy.edition_id)
    if edition is None:
        raise not_found("书目不存在")
    return edition


def _renumber_level(db: Session, level_code: str) -> None:
    """把某层在架实体册按 (shelf_order, id) 重新编号为 1..N（两阶段避免唯一索引冲突）。"""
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
        c.shelf_order = _NEG_OFFSET - idx
    db.flush()
    for idx, c in enumerate(copies, start=1):
        c.shelf_order = idx
    db.flush()


def _apply_level_order(db: Session, level_code: str, ordered: list[Copy]) -> None:
    """按给定顺序重写层内 1..N（两阶段，先负序后正序）。"""
    for idx, c in enumerate(ordered, start=1):
        c.shelf_order = _NEG_OFFSET - idx
    db.flush()
    for idx, c in enumerate(ordered, start=1):
        c.shelf_order = idx
    db.flush()


def _next_order(db: Session, level_code: str, *, exclude_copy_id: int | None = None) -> int:
    q = select(func.max(Copy.shelf_order)).where(
        Copy.shelf_level_code == level_code, Copy.status == COPY_ON_SHELF
    )
    if exclude_copy_id is not None:
        q = q.where(Copy.id != exclude_copy_id)
    return int(db.scalar(q) or 0) + 1


def _copy_response(db: Session, copy_id: int) -> dict:
    db.expire_all()
    copy = db.get(Copy, copy_id)
    if copy is None:
        raise not_found("实体册不存在")
    edition = db.get(Edition, copy.edition_id)
    if edition is None:
        raise not_found("书目不存在")
    return {"copy": copy_dict(copy), "edition": edition_detail(db, edition)}


def _level_code_from_payload(payload: dict) -> str:
    code = normalize_level_code(payload.get("shelf_level_code"))
    if not code:
        raise AppError(422, "VALIDATION_ERROR", "请选择目标架位", {"field": "shelf_level_code"})
    return code


def _norm_note(raw: Any) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise AppError(422, "VALIDATION_ERROR", "备注必须是文本", {"field": "note"})
    note = raw.strip()
    if not note:
        return None
    if len(note) > MAX_NOTE_LEN:
        raise AppError(422, "VALIDATION_ERROR", f"备注不能超过 {MAX_NOTE_LEN} 个字符", {"field": "note"})
    return note


def _norm_volume_label(raw: Any) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise AppError(422, "VALIDATION_ERROR", "分册标签必须是文本或 null", {"field": "volume_label"})
    label = raw.strip()
    if not label:
        return None
    if len(label) > MAX_VOLUME_LABEL_LEN:
        raise AppError(
            422, "VALIDATION_ERROR", f"分册标签不能超过 {MAX_VOLUME_LABEL_LEN} 个字符", {"field": "volume_label"}
        )
    return label


def _iso(dt) -> str | None:
    return dt.isoformat() if dt is not None else None


# ---------------------------------------------------------------------------
# 移动位置
# ---------------------------------------------------------------------------
def move_copy(
    db: Session, user: User, copy_id: int, payload: dict, request_id: str | None = None
) -> dict:
    actor_id = int(user.id)
    target_code = _level_code_from_payload(payload)
    with COPY_LOCK:
        db.rollback()  # 结束鉴权阶段开启的旧读事务，确保锁内读到最新状态
        copy = _copy_or_404(db, copy_id)
        if copy.status != COPY_ON_SHELF:
            raise conflict(
                "STATE_CONFLICT",
                "仅书架上的实体册可以移动位置，请刷新后重试",
                {"copy_id": copy.id, "status": copy.status},
            )
        target = db.scalar(select(ShelfLevel).where(ShelfLevel.code == target_code))
        if target is None:
            raise not_found(f"目标架位 {target_code} 不存在")
        edition = _edition_or_404(db, copy)
        old_level = copy.shelf_level_code
        old_order = copy.shelf_order
        now = utcnow()
        try:
            if old_level == target_code:
                # 目标层=当前层：移到末尾
                new_order = _next_order(db, target_code, exclude_copy_id=copy.id)
                copy.shelf_order = new_order
                copy.updated_at = now
                db.flush()
                _renumber_level(db, target_code)
            else:
                new_order = _next_order(db, target_code)
                copy.shelf_level_code = target_code
                copy.shelf_order = new_order
                copy.updated_at = now
                db.flush()
                if old_level:
                    _renumber_level(db, old_level)
                _renumber_level(db, target_code)
            db.refresh(copy)
            record_audit(
                db,
                actor_id,
                "copy.move",
                "copy",
                copy.id,
                before={
                    "edition_id": edition.id,
                    "title": edition.title,
                    "shelf_level_code": old_level,
                    "shelf_order": old_order,
                },
                after={
                    "edition_id": edition.id,
                    "title": edition.title,
                    "copy_id": copy.id,
                    "from_level": old_level,
                    "to_level": target_code,
                    "order": copy.shelf_order,
                    "shelf_level_code": target_code,
                    "shelf_order": copy.shelf_order,
                },
                request_id=request_id,
            )
            db.commit()
        except IntegrityError:
            db.rollback()
            raise conflict("STATE_CONFLICT", "层内顺序已被其他操作改变，请刷新后重试", {"copy_id": copy_id})
        return _copy_response(db, copy_id)


# ---------------------------------------------------------------------------
# 层内上移 / 下移
# ---------------------------------------------------------------------------
def reorder_copy(
    db: Session, user: User, copy_id: int, direction: str, request_id: str | None = None
) -> dict:
    actor_id = int(user.id)
    direction = str(direction or "").strip().lower()
    if direction not in ("up", "down"):
        raise AppError(422, "VALIDATION_ERROR", "direction 只能是 up 或 down", {"field": "direction"})
    with COPY_LOCK:
        db.rollback()
        copy = _copy_or_404(db, copy_id)
        if copy.status != COPY_ON_SHELF:
            raise conflict(
                "STATE_CONFLICT",
                "仅书架上的实体册可以调整层内顺序，请刷新后重试",
                {"copy_id": copy.id, "status": copy.status},
            )
        level_code = copy.shelf_level_code
        if not level_code:
            raise conflict("STATE_CONFLICT", "实体册不在任何架层上，无法调整顺序", {"copy_id": copy.id})
        edition = _edition_or_404(db, copy)
        ordered = list(
            db.scalars(
                select(Copy)
                .where(Copy.shelf_level_code == level_code, Copy.status == COPY_ON_SHELF)
                .order_by(Copy.shelf_order, Copy.id)
            ).all()
        )
        idx = next((i for i, c in enumerate(ordered) if c.id == copy.id), None)
        if idx is None:
            raise conflict("STATE_CONFLICT", "实体册位置已变化，请刷新后重试", {"copy_id": copy.id})
        target_idx = idx - 1 if direction == "up" else idx + 1
        if target_idx < 0:
            raise conflict(
                "STATE_CONFLICT",
                "已经在最前面一本，不能继续上移",
                {"copy_id": copy.id, "shelf_order": copy.shelf_order},
            )
        if target_idx >= len(ordered):
            raise conflict(
                "STATE_CONFLICT",
                "已经在最后面一本，不能继续下移",
                {"copy_id": copy.id, "shelf_order": copy.shelf_order},
            )
        old_order = copy.shelf_order
        ordered[idx], ordered[target_idx] = ordered[target_idx], ordered[idx]
        now = utcnow()
        try:
            _apply_level_order(db, level_code, ordered)
            copy.updated_at = now
            db.flush()
            db.refresh(copy)
            record_audit(
                db,
                actor_id,
                "copy.reorder",
                "copy",
                copy.id,
                before={
                    "edition_id": edition.id,
                    "title": edition.title,
                    "shelf_level_code": level_code,
                    "shelf_order": old_order,
                },
                after={
                    "edition_id": edition.id,
                    "title": edition.title,
                    "copy_id": copy.id,
                    "shelf_level_code": level_code,
                    "direction": direction,
                    "from_order": old_order,
                    "to_order": copy.shelf_order,
                    "order": copy.shelf_order,
                    "shelf_order": copy.shelf_order,
                },
                request_id=request_id,
            )
            db.commit()
        except IntegrityError:
            db.rollback()
            raise conflict("STATE_CONFLICT", "层内顺序已被其他操作改变，请刷新后重试", {"copy_id": copy_id})
        db.expire_all()
        fresh = _copy_or_404(db, copy_id)
        return {"copy": copy_dict(fresh), "level": level_books(db, level_code)}


# ---------------------------------------------------------------------------
# 标记已卖出
# ---------------------------------------------------------------------------
def sell_copy(
    db: Session, user: User, copy_id: int, payload: dict | None = None, request_id: str | None = None
) -> dict:
    actor_id = int(user.id)
    payload = payload or {}
    note = _norm_note(payload.get("note"))
    with COPY_LOCK:
        db.rollback()
        copy = _copy_or_404(db, copy_id)
        if copy.status == COPY_SOLD:
            raise conflict(
                "STATE_CONFLICT",
                "该实体册已标记为已卖出，不能重复操作，请刷新后重试",
                {"copy_id": copy.id, "status": copy.status, "sold_at": _iso(copy.sold_at)},
            )
        if copy.status != COPY_ON_SHELF:
            raise conflict(
                "STATE_CONFLICT",
                "仅书架上的实体册可以标记为已卖出，请刷新后重试",
                {"copy_id": copy.id, "status": copy.status},
            )
        edition = _edition_or_404(db, copy)
        old_level = copy.shelf_level_code
        old_order = copy.shelf_order
        sold_at = utcnow()
        try:
            copy.status = COPY_SOLD
            copy.last_location_code = old_level
            copy.sold_at = sold_at
            copy.sold_note = note
            copy.shelf_level_code = None
            copy.shelf_order = None
            copy.updated_at = sold_at
            db.flush()
            if old_level:
                _renumber_level(db, old_level)
            record_audit(
                db,
                actor_id,
                "copy.sell",
                "copy",
                copy.id,
                before={
                    "edition_id": edition.id,
                    "title": edition.title,
                    "status": COPY_ON_SHELF,
                    "shelf_level_code": old_level,
                    "shelf_order": old_order,
                },
                after={
                    "edition_id": edition.id,
                    "title": edition.title,
                    "copy_id": copy.id,
                    "status": COPY_SOLD,
                    "last_location_code": old_level,
                    "last_order": old_order,
                    "note": note,
                    "sold_note": note,
                    "sold_at": _iso(sold_at),
                },
                request_id=request_id,
            )
            db.commit()
        except IntegrityError:
            db.rollback()
            raise conflict("STATE_CONFLICT", "实体册状态已变化，请刷新后重试", {"copy_id": copy_id})
        return _copy_response(db, copy_id)


# ---------------------------------------------------------------------------
# 重新上架
# ---------------------------------------------------------------------------
def reshelve_copy(
    db: Session, user: User, copy_id: int, payload: dict, request_id: str | None = None
) -> dict:
    actor_id = int(user.id)
    target_code = _level_code_from_payload(payload)
    with COPY_LOCK:
        db.rollback()
        copy = _copy_or_404(db, copy_id)
        if copy.status not in {COPY_SOLD, COPY_PENDING_LOCATION}:
            raise conflict(
                "STATE_CONFLICT",
                "仅已卖出或暂不上架（待定位）的实体册可以重新上架，请刷新后重试",
                {"copy_id": copy.id, "status": copy.status},
            )
        target = db.scalar(select(ShelfLevel).where(ShelfLevel.code == target_code))
        if target is None:
            raise not_found(f"目标架位 {target_code} 不存在")
        edition = _edition_or_404(db, copy)
        preserved_location = copy.last_location_code
        old_sold_at = copy.sold_at
        old_note = copy.sold_note
        old_status = copy.status
        now = utcnow()
        try:
            new_order = _next_order(db, target_code)
            copy.status = COPY_ON_SHELF
            copy.shelf_level_code = target_code
            copy.shelf_order = new_order
            copy.sold_at = None
            copy.sold_note = None
            # last_location_code 保留原值（历史原位置）
            copy.updated_at = now
            db.flush()
            _renumber_level(db, target_code)
            db.refresh(copy)
            record_audit(
                db,
                actor_id,
                "copy.reshelve",
                "copy",
                copy.id,
                before={
                    "edition_id": edition.id,
                    "title": edition.title,
                    "status": old_status,
                    "last_location_code": preserved_location,
                    "sold_at": _iso(old_sold_at),
                    "sold_note": old_note,
                },
                after={
                    "edition_id": edition.id,
                    "title": edition.title,
                    "copy_id": copy.id,
                    "status": COPY_ON_SHELF,
                    "from_level": None,
                    "to_level": target_code,
                    "shelf_level_code": target_code,
                    "order": copy.shelf_order,
                    "shelf_order": copy.shelf_order,
                    "last_location_code": preserved_location,
                },
                request_id=request_id,
            )
            db.commit()
        except IntegrityError:
            db.rollback()
            raise conflict("STATE_CONFLICT", "层内顺序已被其他操作改变，请刷新后重试", {"copy_id": copy_id})
        return _copy_response(db, copy_id)


# ---------------------------------------------------------------------------
# 修改分册标签（不改变状态/位置）
# ---------------------------------------------------------------------------
def edit_copy(
    db: Session, user: User, copy_id: int, payload: dict, request_id: str | None = None
) -> dict:
    actor_id = int(user.id)
    if "volume_label" not in payload:
        raise AppError(422, "VALIDATION_ERROR", "缺少 volume_label 字段", {"field": "volume_label"})
    new_label = _norm_volume_label(payload.get("volume_label"))
    with COPY_LOCK:
        db.rollback()
        copy = _copy_or_404(db, copy_id)
        edition = _edition_or_404(db, copy)
        old_label = copy.volume_label
        try:
            copy.volume_label = new_label
            copy.updated_at = utcnow()
            db.flush()
            record_audit(
                db,
                actor_id,
                "copy.edit",
                "copy",
                copy.id,
                before={
                    "edition_id": edition.id,
                    "title": edition.title,
                    "volume_label": old_label,
                },
                after={
                    "edition_id": edition.id,
                    "title": edition.title,
                    "copy_id": copy.id,
                    "volume_label": new_label,
                    "status": copy.status,
                    "shelf_level_code": copy.shelf_level_code,
                },
                request_id=request_id,
            )
            db.commit()
        except IntegrityError:
            db.rollback()
            raise conflict("STATE_CONFLICT", "实体册数据已变化，请刷新后重试", {"copy_id": copy_id})
        return _copy_response(db, copy_id)
