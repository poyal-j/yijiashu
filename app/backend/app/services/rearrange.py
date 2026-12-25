"""V1.2 书架拍照整理：任务、照片裁剪、识别合并、校对、对账、应用与撤销。

设计要点：
- 任务创建即锁定馆藏写操作（main 中间件调用 lock_blocker）；应用/取消/撤销解锁；
- expected_json = 创建时范围内全部在架复本快照（应到清单）；不单设快照表；
- 槽位（slots）保存 AI 匹配/人工改选/待确认占位；缺失由“应到 - 已分配”实时推导；
- 只有人工“应用”才改 copies；应用保存全量 before/after 快照供撤销校验；
- 照片存 covers/rearrange/{task}/...，复用现有 covers 备份；只发送裁剪图给模型。
"""
from __future__ import annotations

import base64
import json
import re
import uuid
from collections import defaultdict
from datetime import datetime, timezone
from difflib import SequenceMatcher
from io import BytesIO
from pathlib import Path
from typing import Any

from PIL import Image, ImageOps, UnidentifiedImageError
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from ..config import get_settings
from ..constants import (
    COPY_ON_SHELF,
    COPY_PENDING_LOCATION,
    COPY_SOLD,
)
from ..db import SessionLocal, utcnow
from ..errors import AppError, conflict, not_found
from ..models import (
    Copy,
    Edition,
    RearrangeMissing,
    RearrangePhoto,
    RearrangeSlot,
    RearrangeTask,
    Shelf,
    ShelfLevel,
    User,
)
from . import rearrange_ai
from .audit import record_audit
from .level_photo import level_photo_url
from .rules import get_authors
from .serializers import level_label

TASK_ACTIVE = {"draft", "reviewing", "ready"}
TASK_EDITABLE = TASK_ACTIVE
ALLOWED_IMAGE_FORMATS = {"JPEG", "PNG", "WEBP"}
MAX_ORIGINAL_SIDE = 2400
MAX_COVER_SIDE = 1800
MAX_LEVELS = 40
SCOPE_TYPES = {"all", "shelves", "levels"}


# ---------------------------------------------------------------------------
# 基础 / 开关 / 锁
# ---------------------------------------------------------------------------
def ensure_enabled() -> None:
    if not get_settings().rearrange_enabled:
        raise AppError(404, "REARRANGE_DISABLED", "「整理书架」功能尚未开启")


def get_active_task(db: Session | None = None) -> RearrangeTask | None:
    own = db is None
    if own:
        db = SessionLocal()
    try:
        return db.scalar(
            select(RearrangeTask).where(RearrangeTask.status.in_(TASK_ACTIVE)).order_by(RearrangeTask.id.desc())
        )
    finally:
        if own:
            db.close()


def lock_blocker() -> dict | None:
    """供 main 中间件调用：有进行中整理任务时阻止馆藏写操作。"""
    settings = get_settings()
    if not settings.rearrange_enabled:
        return None
    try:
        with SessionLocal() as db:
            task = get_active_task(db)
            if task is None:
                return None
            return {
                "task_id": task.id,
                "status": task.status,
                "scope_label": task.scope_label,
                "expected_count": task.expected_count,
                "created_by": task.created_by,
            }
    except Exception:  # noqa: BLE001 - 表尚未迁移/数据库异常时不阻塞其他功能
        return None


def _task_or_404(db: Session, task_id: int) -> RearrangeTask:
    task = db.get(RearrangeTask, int(task_id))
    if task is None:
        raise not_found("整理任务不存在")
    return task


def _ensure_editable(task: RearrangeTask) -> None:
    if task.status not in TASK_EDITABLE:
        raise conflict(
            "REARRANGE_NOT_EDITABLE",
            "该整理任务已结束，不能继续修改",
            {"task_id": task.id, "status": task.status},
        )


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt is not None else None


def _parse_dt(value: Any) -> datetime | None:
    if not value:
        return None
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value))
    except Exception:  # noqa: BLE001
        return None


def _author_names(item: dict) -> list[str]:
    names: list[str] = []
    for a in item.get("authors") or []:
        if isinstance(a, dict):
            n = str(a.get("name") or "").strip()
        else:
            n = str(a).strip()
        if n:
            names.append(n)
    return names


def _author_text(item: dict) -> str:
    return "、".join(_author_names(item)) or "—"


def _author_text_from_edition(ed: Edition) -> str:
    return "、".join(str(a.get("name") or "") for a in get_authors(ed) if a.get("name")) or "—"


# ---------------------------------------------------------------------------
# 范围 / 应到清单 / 候选
# ---------------------------------------------------------------------------
def _all_levels(db: Session) -> list[dict]:
    rows = db.execute(
        select(ShelfLevel, Shelf)
        .join(Shelf, Shelf.id == ShelfLevel.shelf_id)
        .order_by(Shelf.sort_order, Shelf.id, ShelfLevel.level_no, ShelfLevel.id)
    ).all()
    return [
        {
            "code": lv.code,
            "shelf_code": sh.code,
            "shelf_name": sh.name,
            "level_no": lv.level_no,
            "photo_url": level_photo_url(lv),
        }
        for lv, sh in rows
    ]


def _normalize_scope(db: Session, scope_type: str | None, scope: dict | None) -> tuple[str, dict, list[dict], str]:
    st = str(scope_type or "").strip().lower()
    if st not in SCOPE_TYPES:
        raise AppError(422, "VALIDATION_ERROR", "整理范围类型不正确（all/shelves/levels）")
    scope = scope or {}
    all_levels = _all_levels(db)
    if st == "all":
        levels = all_levels
        scope_json = {}
        label = f"全馆（{len(all_levels)} 层）"
    elif st == "shelves":
        raw = scope.get("shelves") or []
        wanted = [str(x).strip().upper() for x in raw if str(x).strip()]
        if not wanted:
            raise AppError(422, "VALIDATION_ERROR", "请选择至少一个书架")
        existing = {sh.code for sh in db.scalars(select(Shelf)).all()}
        bad = [c for c in wanted if c not in existing]
        if bad:
            raise AppError(422, "VALIDATION_ERROR", f"书架不存在：{'、'.join(bad)}")
        wanted = sorted(set(wanted), key=lambda c: c)
        levels = [lv for lv in all_levels if lv["shelf_code"] in wanted]
        scope_json = {"shelves": wanted}
        label = f"{'、'.join(wanted)} 架（{len(levels)} 层）"
    else:
        raw = scope.get("levels") or []
        wanted = [str(x).strip().upper() for x in raw if str(x).strip()]
        if not wanted:
            raise AppError(422, "VALIDATION_ERROR", "请选择至少一个层位")
        existing = {lv["code"] for lv in all_levels}
        bad = [c for c in wanted if c not in existing]
        if bad:
            raise AppError(422, "VALIDATION_ERROR", f"层位不存在：{'、'.join(bad)}")
        wanted = [lv["code"] for lv in all_levels if lv["code"] in set(wanted)]
        levels = [lv for lv in all_levels if lv["code"] in set(wanted)]
        scope_json = {"levels": wanted}
        label = f"{'、'.join(wanted)}（{len(levels)} 层）"
    if not levels:
        raise AppError(422, "VALIDATION_ERROR", "所选范围内没有可整理的层位")
    if len(levels) > MAX_LEVELS:
        raise AppError(422, "VALIDATION_ERROR", f"单次任务最多 {MAX_LEVELS} 个目标层，请分批整理")
    return st, scope_json, levels, label


def _scope_levels(db: Session, task: RearrangeTask) -> list[dict]:
    all_levels = _all_levels(db)
    st = task.scope_type
    if st == "all":
        return all_levels
    scope = task.scope_json or {}
    if st == "shelves":
        wanted = set(scope.get("shelves") or [])
        return [lv for lv in all_levels if lv["shelf_code"] in wanted]
    wanted = set(scope.get("levels") or [])
    return [lv for lv in all_levels if lv["code"] in wanted]


def _expected_rows(db: Session, level_codes: list[str]) -> list[dict]:
    if not level_codes:
        return []
    level_order = {code: idx for idx, code in enumerate(level_codes)}
    rows = db.execute(
        select(Copy, Edition)
        .join(Edition, Edition.id == Copy.edition_id)
        .where(Copy.status == COPY_ON_SHELF, Copy.shelf_level_code.in_(level_codes))
    ).all()
    rows = sorted(
        rows,
        key=lambda pair: (level_order.get(pair[0].shelf_level_code or "", 999), pair[0].shelf_order or 0, pair[0].id),
    )
    author_cache: dict[int, list[dict]] = {}
    expected: list[dict] = []
    for cp, ed in rows:
        if ed.id not in author_cache:
            author_cache[ed.id] = get_authors(ed)
        expected.append(
            {
                "copy_id": cp.id,
                "edition_id": ed.id,
                "title": ed.title,
                "authors": author_cache[ed.id],
                "author_text": "、".join(str(a.get("name") or "") for a in author_cache[ed.id] if a.get("name")) or "—",
                "isbn13": ed.isbn13,
                "volume_label": cp.volume_label,
                "old_level": cp.shelf_level_code,
                "old_order": cp.shelf_order,
            }
        )
    return expected


def _candidates_from_expected(expected: list[dict]) -> list[dict]:
    by_ed: dict[int, dict] = {}
    for e in expected:
        c = by_ed.get(e["edition_id"])
        if c is None:
            by_ed[e["edition_id"]] = {
                "edition_id": e["edition_id"],
                "title": e.get("title"),
                "authors": e.get("authors") or [],
                "isbn13": e.get("isbn13"),
                "copies": 1,
            }
        else:
            c["copies"] += 1
    return list(by_ed.values())


def preview_scope(db: Session, payload: dict) -> dict:
    ensure_enabled()
    st, scope_json, levels, label = _normalize_scope(db, payload.get("scope_type"), payload.get("scope"))
    expected = _expected_rows(db, [lv["code"] for lv in levels])
    editions = {e["edition_id"] for e in expected}
    return {
        "scope_type": st,
        "scope": scope_json,
        "scope_label": label,
        "levels": levels,
        "level_count": len(levels),
        "expected_count": len(expected),
        "edition_count": len(editions),
        "nonempty_levels": sorted({e["old_level"] for e in expected if e["old_level"]}),
        "estimated_photos": max(1, len({e["old_level"] for e in expected if e["old_level"]})),
    }


# ---------------------------------------------------------------------------
# 任务创建 / 查询
# ---------------------------------------------------------------------------
def create_task(db: Session, user: User, payload: dict, request_id: str | None = None) -> dict:
    ensure_enabled()
    active = get_active_task(db)
    if active is not None:
        raise conflict(
            "REARRANGE_ACTIVE_TASK",
            "已有进行中的整理任务，请先完成或取消后再新建",
            {"task_id": active.id, "status": active.status, "scope_label": active.scope_label},
        )
    st, scope_json, levels, label = _normalize_scope(db, payload.get("scope_type"), payload.get("scope"))
    expected = _expected_rows(db, [lv["code"] for lv in levels])
    if not expected:
        raise AppError(422, "REARRANGE_EMPTY_SCOPE", "所选范围内没有在架书籍，无法创建整理任务")
    task = RearrangeTask(
        status="draft",
        scope_type=st,
        scope_json=scope_json,
        scope_label=label,
        expected_count=len(expected),
        expected_json=expected,
        created_by=user.id,
        usage_json={},
        summary_json={},
    )
    db.add(task)
    db.flush()
    record_audit(
        db,
        user.id,
        "shelf.rearrange.create",
        "rearrange_task",
        task.id,
        after={
            "scope_type": st,
            "scope_label": label,
            "expected_count": len(expected),
            "levels": [lv["code"] for lv in levels],
        },
        request_id=request_id,
    )
    db.commit()
    db.refresh(task)
    return task_detail(db, task)


def _task_or_404_and_editable(db: Session, task_id: int) -> RearrangeTask:
    task = _task_or_404(db, task_id)
    _ensure_editable(task)
    return task


def list_tasks(db: Session, limit: int = 30) -> dict:
    ensure_enabled()
    tasks = db.scalars(select(RearrangeTask).order_by(RearrangeTask.id.desc()).limit(limit)).all()
    users = {u.id: u.display_name for u in db.scalars(select(User)).all()}
    items = []
    for t in tasks:
        items.append(
            {
                "id": t.id,
                "status": t.status,
                "scope_type": t.scope_type,
                "scope_label": t.scope_label,
                "expected_count": t.expected_count,
                "created_by_name": users.get(t.created_by, "—"),
                "created_at": t.created_at,
                "applied_at": t.applied_at,
                "undone_at": t.undone_at,
                "summary": t.summary_json or {},
            }
        )
    active = get_active_task(db)
    return {
        "items": items,
        "active_task_id": active.id if active else None,
        "enabled": get_settings().rearrange_enabled,
    }


def status_info(db: Session) -> dict:
    enabled = get_settings().rearrange_enabled
    active = get_active_task(db) if enabled else None
    users = {u.id: u.display_name for u in db.scalars(select(User)).all()} if active else {}
    return {
        "enabled": enabled,
        "active_task": (
            {
                "id": active.id,
                "status": active.status,
                "scope_label": active.scope_label,
                "expected_count": active.expected_count,
                "created_by_name": users.get(active.created_by, "—"),
                "created_at": active.created_at,
            }
            if active
            else None
        ),
    }


# ---------------------------------------------------------------------------
# 图片处理
# ---------------------------------------------------------------------------
def _validate_and_load_image(data: bytes) -> Image.Image:
    if not data:
        raise AppError(422, "INVALID_REARRANGE_PHOTO", "照片为空，请重新选择")
    try:
        img = Image.open(BytesIO(data))
        fmt = (img.format or "").upper()
        img.load()
    except (UnidentifiedImageError, OSError, ValueError):
        raise AppError(422, "INVALID_REARRANGE_PHOTO", "请选择真实的 JPG/PNG/WebP 照片")
    if fmt not in ALLOWED_IMAGE_FORMATS:
        raise AppError(422, "INVALID_REARRANGE_PHOTO", "仅支持 JPG/PNG/WebP 照片")
    img = ImageOps.exif_transpose(img)
    if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
        rgba = img.convert("RGBA")
        bg = Image.new("RGB", rgba.size, (255, 255, 255))
        bg.paste(rgba, mask=rgba.split()[-1])
        img = bg
    else:
        img = img.convert("RGB")
    img.thumbnail((MAX_ORIGINAL_SIDE, MAX_ORIGINAL_SIDE), Image.Resampling.LANCZOS)
    return img


def _to_jpeg(img: Image.Image, max_side: int = MAX_ORIGINAL_SIDE, quality: int = 88) -> bytes:
    out = Image.new("RGB", img.size, (255, 255, 255))
    out.paste(img)
    out.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
    buf = BytesIO()
    out.save(buf, format="JPEG", quality=quality, optimize=True)
    return buf.getvalue()


def _parse_crop(raw: Any) -> tuple[float, float, float, float] | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:  # noqa: BLE001
            raise AppError(422, "VALIDATION_ERROR", "裁剪参数格式不正确")
    if not isinstance(raw, dict):
        raise AppError(422, "VALIDATION_ERROR", "裁剪参数格式不正确")
    try:
        x1 = float(raw.get("x1", 0.0))
        y1 = float(raw.get("y1", 0.0))
        x2 = float(raw.get("x2", 1.0))
        y2 = float(raw.get("y2", 1.0))
    except (TypeError, ValueError):
        raise AppError(422, "VALIDATION_ERROR", "裁剪参数必须是 0–1 的数字")
    x1, x2 = max(0.0, min(1.0, x1)), max(0.0, min(1.0, x2))
    y1, y2 = max(0.0, min(1.0, y1)), max(0.0, min(1.0, y2))
    if x2 - x1 < 0.05 or y2 - y1 < 0.05:
        raise AppError(422, "VALIDATION_ERROR", "裁剪区域太小，请重新框选目标层")
    return x1, y1, x2, y2


def _crop_image(img: Image.Image, crop: tuple[float, float, float, float]) -> Image.Image:
    w, h = img.size
    x1, y1, x2, y2 = crop
    box = (int(round(x1 * w)), int(round(y1 * h)), int(round(x2 * w)), int(round(y2 * h)))
    box = (max(0, box[0]), max(0, box[1]), min(w, box[2]), min(h, box[3]))
    if box[2] - box[0] < 10 or box[3] - box[1] < 10:
        raise AppError(422, "VALIDATION_ERROR", "裁剪区域太小，请重新框选目标层")
    return img.crop(box)


def _task_dir(task_id: int) -> Path:
    d = get_settings().rearrange_path / str(task_id)
    d.mkdir(parents=True, exist_ok=True)
    return d


def _rel_to_data(path: Path) -> str:
    return path.resolve().relative_to(get_settings().data_path.resolve()).as_posix()


def _abs_file(rel: str | None) -> Path | None:
    if not rel:
        return None
    root = get_settings().data_path.resolve()
    p = (root / rel).resolve()
    if root not in p.parents and p != root:
        return None
    return p


def _save_task_image(task_id: int, kind: str, data: bytes) -> str:
    name = f"{kind}-{uuid.uuid4().hex[:12]}.jpg"
    path = _task_dir(task_id) / name
    path.write_bytes(data)
    return _rel_to_data(path)


def photo_image_path(photo: RearrangePhoto, kind: str = "crop") -> Path | None:
    if kind == "original":
        return _abs_file(photo.original_path)
    return _abs_file(photo.crop_path or photo.original_path)


# ---------------------------------------------------------------------------
# 对账 / 复本分配
# ---------------------------------------------------------------------------
def _slot_edition(slot: RearrangeSlot) -> int | None:
    return slot.edition_id


def reconcile_task(db: Session, task: RearrangeTask) -> dict:
    """计算并持久化槽位复本分配、缺失、冲突（不 commit）。

    规则：
    - 应到复本 = expected_json；每册最多分给一个槽位；已标记暂不上架/卖出的复本不参与自动分配；
    - 显式指定的 copy_id 若合法则保留（会取消该复本的暂不上架/卖出标记）；
    - 自动分配优先应到复本，其次对“范围内没有该书的书目”使用全馆在架复本（范围外移入）；
    - missing = 应到 - 已分配；有 pending_location/sold 决定的算已解决；
    - blockers = 待确认槽位 / 复本不足 / 未解决缺失 / 未拍照层 / 应到快照已变化。
    """
    expected: list[dict] = list(task.expected_json or [])
    expected_by_copy = {int(e["copy_id"]): e for e in expected}
    expected_edition_ids = {int(e["edition_id"]) for e in expected}
    slots = list(db.scalars(select(RearrangeSlot).where(RearrangeSlot.task_id == task.id).order_by(
        RearrangeSlot.target_level_code, RearrangeSlot.position, RearrangeSlot.id
    )).all())
    photos = list(db.scalars(select(RearrangePhoto).where(RearrangePhoto.task_id == task.id)).all())
    resolutions = {m.copy_id: m for m in db.scalars(select(RearrangeMissing).where(RearrangeMissing.task_id == task.id)).all()}

    # 1) 应到快照是否仍与当前库一致（锁期间不应变化；防止绕过或异常）
    blockers: list[dict] = []
    if expected_by_copy:
        current = {c.id: c for c in db.scalars(select(Copy).where(Copy.id.in_(list(expected_by_copy)))).all()}
        stale = []
        for cid, e in expected_by_copy.items():
            c = current.get(cid)
            if (
                c is None
                or c.status != COPY_ON_SHELF
                or c.shelf_level_code != e.get("old_level")
                or c.shelf_order != e.get("old_order")
            ):
                stale.append({"copy_id": cid, "title": e.get("title"), "old_level": e.get("old_level")})
        for s in stale[:20]:
            blockers.append(
                {
                    "type": "stale",
                    "copy_id": s["copy_id"],
                    "message": f"《{s.get('title') or '未命名'}》在任务创建后被改动，请取消任务后重新开始",
                }
            )
        if len(stale) > 20:
            blockers.append({"type": "stale", "message": f"另有 {len(stale) - 20} 册在任务创建后被改动"})

    # 2) 校验显式 copy_id
    used: set[int] = set()
    for s in slots:
        cid = s.copy_id
        if cid is None:
            continue
        c = db.get(Copy, cid)
        ok = (
            c is not None
            and c.status == COPY_ON_SHELF
            and s.edition_id is not None
            and c.edition_id == s.edition_id
            and cid not in used
        )
        if ok:
            used.add(cid)
        else:
            s.copy_id = None
    # 显式分配了已标记待定位/卖出的应到复本 → 取消该标记
    for cid in list(resolutions):
        if cid in used:
            db.delete(resolutions.pop(cid))

    # 3) 自动分配
    resolved = set(resolutions)
    available: dict[int, list[int]] = defaultdict(list)
    for e in expected:
        cid = int(e["copy_id"])
        if cid in used or cid in resolved:
            continue
        available[int(e["edition_id"])].append(cid)
    for s in slots:
        if s.edition_id is None or s.copy_id is not None:
            continue
        pool = available.get(int(s.edition_id))
        if pool:
            cid = pool.pop(0)
            used.add(cid)
            s.copy_id = cid
            continue
        if int(s.edition_id) not in expected_edition_ids:
            # 范围外移入：使用全馆在架复本（优先未使用、非应到）
            ext = db.scalars(
                select(Copy)
                .where(Copy.edition_id == int(s.edition_id), Copy.status == COPY_ON_SHELF)
                .order_by(Copy.shelf_level_code, Copy.shelf_order, Copy.id)
            ).all()
            pick = next((c.id for c in ext if c.id not in used and c.id not in expected_by_copy), None)
            if pick is not None:
                used.add(pick)
                s.copy_id = pick

    # 4) 缺失与冲突
    missing: list[dict] = []
    for e in expected:
        cid = int(e["copy_id"])
        if cid in used:
            continue
        res = resolutions.get(cid)
        missing.append(
            {
                "copy_id": cid,
                "edition_id": int(e["edition_id"]),
                "title": e.get("title"),
                "authors": e.get("authors") or [],
                "author_text": e.get("author_text") or _author_text(e),
                "isbn13": e.get("isbn13"),
                "volume_label": e.get("volume_label"),
                "old_level": e.get("old_level"),
                "old_order": e.get("old_order"),
                "resolution": res.resolution if res else None,
                "unresolved": res is None,
            }
        )
    for s in slots:
        if s.edition_id is None:
            blockers.append(
                {
                    "type": "unresolved_slot",
                    "slot_id": s.id,
                    "level_code": s.target_level_code,
                    "position": s.position,
                    "message": f"{s.target_level_code} 第 {s.position} 个位置尚未确认书目（可改选/删除/标为非书）",
                }
            )
        elif s.copy_id is None:
            blockers.append(
                {
                    "type": "copy_shortage",
                    "slot_id": s.id,
                    "level_code": s.target_level_code,
                    "position": s.position,
                    "message": f"{s.target_level_code} 第 {s.position} 个位置的复本不足或已被占用，请改选书目/复本",
                }
            )
    unresolved_missing = [m for m in missing if m["unresolved"]]
    for m in unresolved_missing[:30]:
        blockers.append(
            {
                "type": "missing",
                "copy_id": m["copy_id"],
                "message": f"未找到《{m.get('title') or '未命名'}》（原 {m.get('old_level') or '—'}），需指定位置、暂不上架或标记已卖出",
            }
        )
    if len(unresolved_missing) > 30:
        blockers.append({"type": "missing", "message": f"另有 {len(unresolved_missing) - 30} 册未找到，请在校对页处理"})

    # 只有“已识别”的照片才提供有效槽位来源；待识别/识别失败的照片不能作为目标层依据
    photo_levels = {p.target_level_code for p in photos if p.status == "recognized"}
    slot_levels = {s.target_level_code for s in slots}
    for lv in sorted(slot_levels):
        if lv not in photo_levels:
            blockers.append(
                {"type": "level_no_photo", "level_code": lv, "message": f"{lv} 有槽位但没有已识别的照片，请重新识别该层照片"}
            )
    if not photos:
        blockers.append({"type": "no_photo", "message": "尚未上传任何目标层照片"})
    if not slots and photos:
        blockers.append({"type": "no_slots", "message": "照片尚未识别出任何槽位，请识别或手动插入/检查照片"})

    # 5) 清理不再属于应到的缺失决定；槽位归属可能变化
    for cid in list(resolutions):
        if cid not in expected_by_copy or cid in used:
            db.delete(resolutions.pop(cid))
    db.flush()
    return {
        "slots": slots,
        "missing": missing,
        "blockers": blockers,
        "unresolved_missing": unresolved_missing,
        "used_copy_ids": used,
        "resolutions": resolutions,
    }


def _refresh_task_status(db: Session, task: RearrangeTask, state: dict | None = None) -> dict:
    if task.status not in TASK_EDITABLE:
        return state or {}
    state = state or reconcile_task(db, task)
    photo_count = db.scalar(select(func.count(RearrangePhoto.id)).where(RearrangePhoto.task_id == task.id)) or 0
    if photo_count == 0:
        task.status = "draft"
    elif state["blockers"]:
        task.status = "reviewing"
    else:
        task.status = "ready"
    db.flush()
    return state


# ---------------------------------------------------------------------------
# 照片
# ---------------------------------------------------------------------------
def _level_in_task(db: Session, task: RearrangeTask, level_code: str) -> dict:
    code = str(level_code or "").strip().upper()
    levels = {lv["code"]: lv for lv in _scope_levels(db, task)}
    if code not in levels:
        raise AppError(422, "VALIDATION_ERROR", f"层位 {code} 不在本次整理范围内")
    return levels[code]


def add_photo(
    db: Session,
    user: User,
    task_id: int,
    level_code: str,
    data: bytes,
    *,
    crop: Any = None,
    request_id: str | None = None,
) -> dict:
    task = _task_or_404_and_editable(db, task_id)
    lv = _level_in_task(db, task, level_code)
    code = lv["code"]
    settings = get_settings()
    existing_count = db.scalar(
        select(func.count(RearrangePhoto.id)).where(RearrangePhoto.task_id == task.id, RearrangePhoto.target_level_code == code)
    ) or 0
    if existing_count >= settings.rearrange_max_photos_per_level:
        raise AppError(422, "VALIDATION_ERROR", f"每层最多上传 {settings.rearrange_max_photos_per_level} 张识别照片")
    img = _validate_and_load_image(data)
    original_bytes = _to_jpeg(img)
    crop_tuple = _parse_crop(crop)
    original_rel = _save_task_image(task.id, f"orig-{code}", original_bytes)
    crop_rel = None
    crop_dims = img.size
    if crop_tuple is not None:
        cropped = _crop_image(img, crop_tuple)
        crop_bytes = _to_jpeg(cropped, MAX_ORIGINAL_SIDE, 90)
        crop_rel = _save_task_image(task.id, f"crop-{code}", crop_bytes)
        crop_dims = cropped.size
    next_seq = (
        db.scalar(
            select(func.max(RearrangePhoto.sequence)).where(RearrangePhoto.task_id == task.id, RearrangePhoto.target_level_code == code)
        )
        or 0
    ) + 1
    photo = RearrangePhoto(
        task_id=task.id,
        target_level_code=code,
        sequence=int(next_seq),
        original_path=original_rel,
        crop_path=crop_rel,
        crop_json=({"x1": crop_tuple[0], "y1": crop_tuple[1], "x2": crop_tuple[2], "y2": crop_tuple[3]} if crop_tuple else None),
        width=int(crop_dims[0]),
        height=int(crop_dims[1]),
        status="pending",
    )
    db.add(photo)
    db.flush()
    record_audit(
        db,
        user.id,
        "shelf.rearrange.photo.add",
        "rearrange_task",
        task.id,
        after={"photo_id": photo.id, "target_level_code": code, "sequence": photo.sequence, "cropped": crop_rel is not None},
        request_id=request_id,
    )
    _refresh_task_status(db, task)
    db.commit()
    db.refresh(task)
    return task_detail(db, task)


def _photo_or_404(db: Session, task: RearrangeTask, photo_id: int) -> RearrangePhoto:
    photo = db.get(RearrangePhoto, int(photo_id))
    if photo is None or photo.task_id != task.id:
        raise not_found("整理照片不存在")
    return photo


def _delete_file(rel: str | None) -> None:
    p = _abs_file(rel)
    if p and p.exists():
        try:
            p.unlink()
        except Exception:  # noqa: BLE001
            pass


def _recalculate_photo_tokens(db: Session, task: RearrangeTask) -> dict:
    photos = db.scalars(select(RearrangePhoto).where(RearrangePhoto.task_id == task.id)).all()
    prompt = completion = 0
    cost = 0.0
    calls = 0
    for p in photos:
        t = p.tokens_json or {}
        prompt += int(t.get("prompt_tokens") or 0)
        completion += int(t.get("completion_tokens") or 0)
        cost += float(p.cost_cny or 0)
        if p.status in {"recognized", "failed"} and t:
            calls += 1
    usage = {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": prompt + completion,
        "cost_cny": round(cost, 6),
        "calls": calls,
    }
    task.usage_json = usage
    return usage


def update_photo(db: Session, user: User, task_id: int, photo_id: int, payload: dict, request_id: str | None = None) -> dict:
    task = _task_or_404_and_editable(db, task_id)
    photo = _photo_or_404(db, task, photo_id)
    crop_changed = False
    sequence_changed = False
    if "crop" in payload:
        crop_tuple = _parse_crop(payload.get("crop"))
        orig_path = _abs_file(photo.original_path)
        if orig_path is None or not orig_path.exists():
            raise AppError(422, "REARRANGE_PHOTO_MISSING", "原图不存在，请删除后重新上传")
        img = _validate_and_load_image(orig_path.read_bytes())
        old_crop = photo.crop_path
        if crop_tuple is None:
            photo.crop_path = None
            photo.crop_json = None
            photo.width, photo.height = img.size
        else:
            cropped = _crop_image(img, crop_tuple)
            rel = _save_task_image(task.id, f"crop-{photo.target_level_code}", _to_jpeg(cropped, MAX_ORIGINAL_SIDE, 90))
            photo.crop_path = rel
            photo.crop_json = {"x1": crop_tuple[0], "y1": crop_tuple[1], "x2": crop_tuple[2], "y2": crop_tuple[3]}
            photo.width, photo.height = cropped.size
            if old_crop and old_crop != rel:
                _delete_file(old_crop)
        crop_changed = True
    if "sequence" in payload and payload.get("sequence") is not None:
        seq = int(payload["sequence"])
        if seq < 1 or seq > get_settings().rearrange_max_photos_per_level:
            raise AppError(422, "VALIDATION_ERROR", "照片顺序超出范围")
        if seq != photo.sequence:
            photo.sequence = seq
            sequence_changed = True
    if crop_changed or sequence_changed:
        photo.status = "pending"
        photo.error = None
        photo.result_json = None
        db.flush()
        _rebuild_level_slots(db, task, photo.target_level_code)
    record_audit(
        db,
        user.id,
        "shelf.rearrange.photo.update",
        "rearrange_task",
        task.id,
        after={"photo_id": photo.id, "crop_changed": crop_changed, "sequence_changed": sequence_changed},
        request_id=request_id,
    )
    _refresh_task_status(db, task)
    db.commit()
    db.refresh(task)
    return task_detail(db, task)


def delete_photo(db: Session, user: User, task_id: int, photo_id: int, request_id: str | None = None) -> dict:
    task = _task_or_404_and_editable(db, task_id)
    photo = _photo_or_404(db, task, photo_id)
    level = photo.target_level_code
    _delete_file(photo.original_path)
    _delete_file(photo.crop_path)
    db.delete(photo)
    db.flush()
    _rebuild_level_slots(db, task, level)
    record_audit(
        db,
        user.id,
        "shelf.rearrange.photo.delete",
        "rearrange_task",
        task.id,
        before={"photo_id": photo_id, "target_level_code": level},
        request_id=request_id,
    )
    _refresh_task_status(db, task)
    db.commit()
    db.refresh(task)
    return task_detail(db, task)


# ---------------------------------------------------------------------------
# 识别与合并
# ---------------------------------------------------------------------------
MAX_MERGE_WINDOW = 30


def _norm_match_text(value: Any) -> str:
    """仅用于跨图去重比对的文本归一化（保留中英文/数字，去标点空白）。"""
    return re.sub(r"[\s《》【】\[\]（）()〈〉<>“”\"'‘’·•,，。.、;；:：!！?？\-—_/\\…]+", "", str(value or "")).lower()


def _text_similarity(a: Any, b: Any) -> float:
    na, nb = _norm_match_text(a), _norm_match_text(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    if len(na) >= 4 and (na in nb or nb in na):
        return 0.95
    return SequenceMatcher(None, na, nb).ratio()


def _loose_book_match(a: dict, b: dict) -> bool:
    """无候选 ID/裁剪残字时的兜底匹配：两张照片的同一本书书脊文字应高度相似。"""
    ca, cb = a.get("candidate_id"), b.get("candidate_id")
    if ca is not None and cb is not None:
        return ca == cb
    sim = _text_similarity(a.get("spine_text"), b.get("spine_text"))
    if ca is None and cb is None:
        return sim >= 0.78
    # 一侧被裁切/识别为未知：要求更高相似度，避免把相邻的相似书名并掉
    return sim >= 0.86


def _best_alignment(existing: list[dict], incoming: list[dict], *, by_candidate: bool) -> tuple[int, int, int, int, int] | None:
    """在前一张尾部与后一张头部找最佳重叠对齐，返回 (前图起, 后图起, 前图止, 后图止, 匹配数)。

    以「书」为锚点做同偏移对齐：允许重叠区内某一侧多出未知占位/少认几本（真实拍摄中
    常见：边界裁切、薄册漏读）；只要连续至少 2 本可信匹配即认为有重叠。by_candidate=True
    只用候选 ID 匹配（最可靠）；失败后再用书脊文字相似度兜底（处理整段都是未知占位）。
    """
    if len(existing) < 2 or len(incoming) < 2:
        return None
    tail_start = max(0, len(existing) - MAX_MERGE_WINDOW)
    tail = existing[tail_start:]
    head = incoming[:MAX_MERGE_WINDOW]
    if by_candidate:
        t_pos = [i for i, b in enumerate(tail) if b.get("candidate_id") is not None]
        h_pos = [i for i, b in enumerate(head) if b.get("candidate_id") is not None]
    else:
        t_pos = list(range(len(tail)))
        h_pos = list(range(len(head)))
    if len(t_pos) < 2 or len(h_pos) < 2:
        return None

    best: tuple[tuple[int, float, int], int, int, int, int, int] | None = None
    for offset in range(-(len(h_pos) - 1), len(t_pos)):
        matches: list[tuple[int, int]] = []
        for hi, h_orig in enumerate(h_pos):
            ti = hi + offset
            if ti < 0 or ti >= len(t_pos):
                continue
            if by_candidate:
                ok = tail[t_pos[ti]].get("candidate_id") == head[h_orig].get("candidate_id")
            else:
                ok = _loose_book_match(tail[t_pos[ti]], head[h_orig])
            if ok:
                matches.append((tail_start + t_pos[ti], h_orig))
        if len(matches) == 1:
            # 只有 1 本重合时，仅接受“前一张最后一本 == 后一张第一本”的紧贴边界，
            # 避免把两张照片里相邻的同版复本/相似书名误并。
            only_ex, only_in = matches[0]
            if not (only_ex == len(existing) - 1 and only_in == 0):
                continue
        elif len(matches) < 2:
            continue
        first_ex, first_in = matches[0]
        last_ex, last_in = matches[-1]
        ex_span = last_ex - first_ex + 1
        in_span = last_in - first_in + 1
        # 重叠区里允许少量未知/漏读，但匹配密度过低通常是重复书名造成的假重叠
        density = len(matches) / max(1, ex_span, in_span)
        if density < 0.5:
            continue
        score = (len(matches), density, -max(ex_span, in_span))
        if best is None or score > best[0]:
            best = (score, first_ex, first_in, last_ex, last_in, len(matches))
    if best is None:
        return None
    return best[1], best[2], best[3], best[4], best[5]


def _merge_overlap(existing: list[dict], incoming: list[dict]) -> int:
    """向后兼容旧调用：仅返回后一张开头连续重复的数量（新算法请用 _merge_books）。"""
    if not existing or not incoming:
        return 0
    for k in range(min(len(existing), len(incoming)), 0, -1):
        if all(
            (a.get("candidate_id") is not None and a.get("candidate_id") == b.get("candidate_id"))
            or _loose_book_match(a, b)
            for a, b in zip(existing[-k:], incoming[:k])
        ):
            return k
    return 0


def _looks_like_split_fragment(book: dict, overlap_same_candidate: list[dict]) -> bool:
    """判断前一张重叠区末尾多出的同候选条目，是否只是同一册被拆出来的残段。

    典型：同一册被 AI 报成两条（书名一条 + 英文作者/副标题一条，常为 low/medium 置信）。
    同版第二册通常书脊文字与重叠区里的同一册高度相似，不能仅凭候选 ID 相同就删掉。
    """
    spine = book.get("spine_text")
    if not _norm_match_text(spine):
        return (book.get("confidence") or "").lower() == "low"
    best = max((_text_similarity(spine, o.get("spine_text")) for o in overlap_same_candidate), default=0.0)
    if best >= 0.5:
        return False
    confidence = (book.get("confidence") or "").lower()
    return confidence in {"low", "medium"} or best < 0.30


def _merge_books(existing: list[dict], incoming: list[dict]) -> list[dict]:
    """把同一层下一张照片的识别结果并入已有槽位序列，自动去掉重叠区的重复书。

    去重规则（详见使用说明）：
    - 先按候选 ID 对齐（至少连续/同偏移 2 本匹配，匹配密度≥0.5）；不足再按书脊文字高度相似兜底；
    - 重叠区以先拍照片的结果为准，后一张在重叠区内的条目（含边界残字/未知）丢弃；
    - 前一张在重叠区之后、后一张没认出的「已匹配书」保留（通常是后一张边缘漏读/薄册）；
    - 前一张重叠区之后的未知占位，若后一张还有新内容则丢弃（多为边缘残字，由后一张接续）；
    - 后一张重叠区之前多出的未知占位，若前一张在重叠区之前已有内容则丢弃（多为裁切残字）；
      已匹配的新书会保留在重叠区之前；匹配不足 2 本时不做去重，直接追加（避免把相邻同版复本误并）。
    """
    if not existing:
        return [dict(b) for b in incoming]
    if not incoming:
        return list(existing)
    overlap = _best_alignment(existing, incoming, by_candidate=True)
    if overlap is None:
        overlap = _best_alignment(existing, incoming, by_candidate=False)
    if overlap is None:
        return existing + [dict(b) for b in incoming]
    ex_start, in_start, ex_end, in_end, _count = overlap
    prefix = existing[:ex_start]
    overlap_part = existing[ex_start : ex_end + 1]
    trailing = existing[ex_end + 1 :]
    leading = incoming[:in_start]
    after = incoming[in_end + 1 :]

    prefix_ids = {b.get("candidate_id") for b in prefix if b.get("candidate_id") is not None}
    kept_leading: list[dict] = []
    for b in leading:
        cid = b.get("candidate_id")
        if cid is not None:
            # 后一张重叠区前若出现前一张前面已有过的书目，视为错位/重复，避免重复加入
            if cid not in prefix_ids:
                kept_leading.append(dict(b))
        elif not prefix:
            # 前一张重叠区前没有内容时，后一张的未知边界可能是真实的新薄册，保留
            kept_leading.append(dict(b))

    after_ids = {b.get("candidate_id") for b in after if b.get("candidate_id") is not None}
    # 后一张重叠区内已经包含的书目：前一张在重叠区末尾多出来的同一书目条目，若书脊文字
    # 明显对不上（典型是“书名 + 英文作者”被拆成两条），按重复片段丢弃；同版第二册文字
    # 相似则保留，避免误删真实复本。
    overlap_by_id: dict[int, list[dict]] = defaultdict(list)
    for b in incoming[in_start : in_end + 1]:
        cid = b.get("candidate_id")
        if cid is not None:
            overlap_by_id[cid].append(b)
    kept_trailing: list[dict] = []
    for b in trailing:
        cid = b.get("candidate_id")
        if cid is None:
            # 后一张在重叠区后还有新内容时，前一张边缘的未知残字由后一张接续，避免重复未知占位
            if not after:
                kept_trailing.append(b)
        elif cid in after_ids:
            continue
        elif cid in overlap_by_id and _looks_like_split_fragment(b, overlap_by_id[cid]):
            continue
        else:
            kept_trailing.append(b)

    return prefix + kept_leading + overlap_part + kept_trailing + [dict(b) for b in after]


def _rebuild_level_slots(db: Session, task: RearrangeTask, level_code: str) -> None:
    photos = db.scalars(
        select(RearrangePhoto)
        .where(RearrangePhoto.task_id == task.id, RearrangePhoto.target_level_code == level_code, RearrangePhoto.status == "recognized")
        .order_by(RearrangePhoto.sequence, RearrangePhoto.id)
    ).all()
    merged: list[dict] = []
    for photo in photos:
        books = [{**b, "photo_id": photo.id} for b in list((photo.result_json or {}).get("books") or [])]
        merged = _merge_books(merged, books)
    for s in db.scalars(
        select(RearrangeSlot).where(RearrangeSlot.task_id == task.id, RearrangeSlot.target_level_code == level_code)
    ).all():
        db.delete(s)
    db.flush()
    for idx, b in enumerate(merged, start=1):
        cid = b.get("candidate_id")
        db.add(
            RearrangeSlot(
                task_id=task.id,
                target_level_code=level_code,
                photo_id=b.get("photo_id"),
                position=idx,
                bbox_json=b.get("bbox"),
                spine_text=str(b.get("spine_text") or "")[:1000],
                suggested_edition_id=int(cid) if cid is not None else None,
                edition_id=int(cid) if cid is not None else None,
                copy_id=None,
                confidence=(b.get("confidence") or "low"),
                is_thin=bool(b.get("is_thin")),
                unknown_reason=str(b.get("unknown_reason") or "")[:500],
                source="ai",
            )
        )
    db.flush()


def rebuild_level_slots(
    db: Session, user: User, task_id: int, level_code: str, request_id: str | None = None
) -> dict:
    """按该层已识别照片重新拼接/去重槽位（不重新调用 AI，会覆盖本层手工校对）。

    用于：识别合并规则升级后修复旧任务、或调整照片顺序/裁剪后人工触发重新合并。
    """
    task = _task_or_404_and_editable(db, task_id)
    code = str(level_code or "").strip().upper()
    levels = {lv["code"] for lv in _scope_levels(db, task)}
    if code not in levels:
        raise AppError(422, "VALIDATION_ERROR", "层位不在本次整理范围内")
    photos = db.scalars(
        select(RearrangePhoto)
        .where(RearrangePhoto.task_id == task.id, RearrangePhoto.target_level_code == code, RearrangePhoto.status == "recognized")
        .order_by(RearrangePhoto.sequence, RearrangePhoto.id)
    ).all()
    if not photos:
        raise AppError(422, "REARRANGE_NO_RECOGNIZED_PHOTO", "该层还没有已识别的照片，请先识别")
    before = db.scalar(
        select(func.count()).select_from(RearrangeSlot).where(RearrangeSlot.task_id == task.id, RearrangeSlot.target_level_code == code)
    ) or 0
    _rebuild_level_slots(db, task, code)
    db.flush()
    after = db.scalar(
        select(func.count()).select_from(RearrangeSlot).where(RearrangeSlot.task_id == task.id, RearrangeSlot.target_level_code == code)
    ) or 0
    state = reconcile_task(db, task)
    _refresh_task_status(db, task, state)
    record_audit(
        db,
        user.id,
        "shelf.rearrange.level.rebuild",
        "rearrange_task",
        task.id,
        after={"target_level_code": code, "photos": [p.id for p in photos], "slots_before": int(before), "slots_after": int(after)},
        request_id=request_id,
    )
    db.commit()
    db.refresh(task)
    return task_detail(db, task)


def recognize_photo(db: Session, user: User, task_id: int, photo_id: int, request_id: str | None = None) -> dict:
    task = _task_or_404_and_editable(db, task_id)
    photo = _photo_or_404(db, task, photo_id)
    img_path = photo_image_path(photo, "crop")
    if img_path is None or not img_path.exists():
        raise AppError(422, "REARRANGE_PHOTO_MISSING", "照片文件不存在，请重新上传")
    candidates = _candidates_from_expected(list(task.expected_json or []))
    all_photos = db.scalars(
        select(RearrangePhoto)
        .where(RearrangePhoto.task_id == task.id, RearrangePhoto.target_level_code == photo.target_level_code)
        .order_by(RearrangePhoto.sequence, RearrangePhoto.id)
    ).all()
    part = f"第 {photo.sequence} 张（共 {len(all_photos)} 张）" if len(all_photos) > 1 else None
    try:
        result = rearrange_ai.recognize(db, img_path.read_bytes(), photo.target_level_code, candidates, part=part)
    except AppError as exc:
        photo.status = "failed"
        photo.error = exc.message[:1000]
        db.flush()
        _recalculate_photo_tokens(db, task)
        record_audit(
            db,
            user.id,
            "shelf.rearrange.recognize",
            "rearrange_task",
            task.id,
            after={"photo_id": photo.id, "target_level_code": photo.target_level_code, "ok": False, "error": exc.message[:300]},
            request_id=request_id,
        )
        db.commit()
        raise
    photo.status = "recognized"
    photo.error = None
    photo.result_json = {
        "books": result["books"],
        "observed_count": result.get("observed_count"),
        "notes": result.get("notes") or "",
        "raw": result.get("raw"),
    }
    photo.model = result["model"]
    photo.prompt_version = result["prompt_version"]
    photo.tokens_json = result["usage"] or {}
    photo.cost_cny = float(result["cost_cny"] or 0)
    db.flush()
    _rebuild_level_slots(db, task, photo.target_level_code)
    _recalculate_photo_tokens(db, task)
    state = reconcile_task(db, task)
    _refresh_task_status(db, task, state)
    record_audit(
        db,
        user.id,
        "shelf.rearrange.recognize",
        "rearrange_task",
        task.id,
        after={
            "photo_id": photo.id,
            "target_level_code": photo.target_level_code,
            "ok": True,
            "books": len(result["books"]),
            "tokens": result["usage"],
            "cost_cny": result["cost_cny"],
        },
        request_id=request_id,
    )
    db.commit()
    db.refresh(task)
    return task_detail(db, task)


# ---------------------------------------------------------------------------
# 槽位 CRUD / 排序 / 缺失
# ---------------------------------------------------------------------------
def _slot_or_404(db: Session, task: RearrangeTask, slot_id: int) -> RearrangeSlot:
    slot = db.get(RearrangeSlot, int(slot_id))
    if slot is None or slot.task_id != task.id:
        raise not_found("槽位不存在")
    return slot


def _normalize_positions(db: Session, task: RearrangeTask, level_code: str) -> None:
    slots = db.scalars(
        select(RearrangeSlot)
        .where(RearrangeSlot.task_id == task.id, RearrangeSlot.target_level_code == level_code)
        .order_by(RearrangeSlot.position, RearrangeSlot.id)
    ).all()
    for idx, s in enumerate(slots, start=1):
        s.position = idx
    db.flush()


def _validate_edition(db: Session, edition_id: Any) -> Edition:
    try:
        eid = int(edition_id)
    except (TypeError, ValueError):
        raise AppError(422, "VALIDATION_ERROR", "书目 ID 不正确")
    ed = db.get(Edition, eid)
    if ed is None or ed.deleted_at is not None:
        raise not_found("书目不存在或已删除")
    return ed


def _validate_copy_for_slot(db: Session, task: RearrangeTask, slot: RearrangeSlot, copy_id: Any) -> Copy:
    try:
        cid = int(copy_id)
    except (TypeError, ValueError):
        raise AppError(422, "VALIDATION_ERROR", "复本 ID 不正确")
    copy = db.get(Copy, cid)
    if copy is None:
        raise not_found("复本不存在")
    if copy.status != COPY_ON_SHELF:
        raise AppError(422, "VALIDATION_ERROR", "只能选择在架复本")
    if slot.edition_id is None or copy.edition_id != slot.edition_id:
        raise AppError(422, "VALIDATION_ERROR", "所选复本与书目不一致")
    other = db.scalar(
        select(RearrangeSlot.id).where(
            RearrangeSlot.task_id == task.id, RearrangeSlot.copy_id == copy.id, RearrangeSlot.id != slot.id
        )
    )
    if other is not None:
        raise conflict("COPY_ALREADY_ASSIGNED", "该复本已分配给其他位置，请先调整原位置", {"slot_id": other})
    return copy


def insert_slot(
    db: Session, user: User, task_id: int, payload: dict, request_id: str | None = None
) -> dict:
    task = _task_or_404_and_editable(db, task_id)
    levels = {lv["code"]: lv for lv in _scope_levels(db, task)}
    code = str(payload.get("target_level_code") or "").strip().upper()
    if code not in levels:
        raise AppError(422, "VALIDATION_ERROR", "目标层位不在本次整理范围内")
    edition = _validate_edition(db, payload["edition_id"]) if payload.get("edition_id") is not None else None
    slots = list(
        db.scalars(
            select(RearrangeSlot)
            .where(RearrangeSlot.task_id == task.id, RearrangeSlot.target_level_code == code)
            .order_by(RearrangeSlot.position, RearrangeSlot.id)
        ).all()
    )
    position = payload.get("position")
    if position is None:
        position = len(slots) + 1
    try:
        position = max(1, min(len(slots) + 1, int(position)))
    except (TypeError, ValueError):
        position = len(slots) + 1
    # shift positions >= position
    for s in reversed(slots):
        if s.position >= position:
            s.position += 1
    slot = RearrangeSlot(
        task_id=task.id,
        target_level_code=code,
        photo_id=None,
        position=position,
        spine_text="",
        edition_id=edition.id if edition else None,
        suggested_edition_id=None,
        copy_id=None,
        confidence=None,
        is_thin=False,
        unknown_reason="人工插入的待确认位置" if edition is None else "",
        source="manual",
    )
    db.add(slot)
    db.flush()
    if payload.get("copy_id") is not None:
        if slot.edition_id is None:
            raise AppError(422, "VALIDATION_ERROR", "请先选择书目再指定复本")
        copy = _validate_copy_for_slot(db, task, slot, payload["copy_id"])
        slot.copy_id = copy.id
    _normalize_positions(db, task, code)
    state = reconcile_task(db, task)
    _refresh_task_status(db, task, state)
    record_audit(
        db,
        user.id,
        "shelf.rearrange.slot.update",
        "rearrange_task",
        task.id,
        after={"op": "insert", "slot_id": slot.id, "target_level_code": code, "position": slot.position, "edition_id": slot.edition_id, "copy_id": slot.copy_id},
        request_id=request_id,
    )
    db.commit()
    db.refresh(task)
    return task_detail(db, task)


def update_slot(
    db: Session, user: User, task_id: int, slot_id: int, payload: dict, request_id: str | None = None
) -> dict:
    task = _task_or_404_and_editable(db, task_id)
    slot = _slot_or_404(db, task, slot_id)
    action = payload.get("action")
    if action in {"delete", "nonbook"}:
        return delete_slot(db, user, task_id, slot_id, request_id=request_id)
    if action == "move" and payload.get("direction") in {"up", "down"}:
        _move_slot(db, task, slot, payload["direction"])
        state = reconcile_task(db, task)
        _refresh_task_status(db, task, state)
        record_audit(db, user.id, "shelf.rearrange.slot.update", "rearrange_task", task.id, after={"op": "move", "slot_id": slot.id, "direction": payload.get("direction")}, request_id=request_id)
        db.commit()
        db.refresh(task)
        return task_detail(db, task)
    if "edition_id" in payload:
        if payload.get("edition_id") is None:
            slot.edition_id = None
            slot.copy_id = None
            slot.source = "manual"
            slot.unknown_reason = slot.unknown_reason or "人工置为待确认位置"
        else:
            ed = _validate_edition(db, payload["edition_id"])
            if slot.edition_id != ed.id:
                slot.copy_id = None
                slot.edition_id = ed.id
                slot.source = "manual"
                slot.unknown_reason = ""
            else:
                slot.edition_id = ed.id
    if "copy_id" in payload:
        if payload.get("copy_id") is None:
            slot.copy_id = None
        else:
            if slot.edition_id is None:
                raise AppError(422, "VALIDATION_ERROR", "请先选择书目再指定复本")
            copy = _validate_copy_for_slot(db, task, slot, payload["copy_id"])
            slot.copy_id = copy.id
            slot.source = "manual"
    if "note" in payload:
        slot.note = str(payload.get("note") or "")[:500]
    if "spine_text" in payload:
        slot.spine_text = str(payload.get("spine_text") or "")[:1000]
    db.flush()
    state = reconcile_task(db, task)
    _refresh_task_status(db, task, state)
    record_audit(
        db,
        user.id,
        "shelf.rearrange.slot.update",
        "rearrange_task",
        task.id,
        after={"op": "update", "slot_id": slot.id, "edition_id": slot.edition_id, "copy_id": slot.copy_id},
        request_id=request_id,
    )
    db.commit()
    db.refresh(task)
    return task_detail(db, task)


def _move_slot(db: Session, task: RearrangeTask, slot: RearrangeSlot, direction: str) -> None:
    slots = list(
        db.scalars(
            select(RearrangeSlot)
            .where(RearrangeSlot.task_id == task.id, RearrangeSlot.target_level_code == slot.target_level_code)
            .order_by(RearrangeSlot.position, RearrangeSlot.id)
        ).all()
    )
    idx = next((i for i, s in enumerate(slots) if s.id == slot.id), None)
    if idx is None:
        return
    other = idx - 1 if direction == "up" else idx + 1
    if other < 0 or other >= len(slots):
        return
    slots[idx], slots[other] = slots[other], slots[idx]
    for i, s in enumerate(slots, start=1):
        s.position = i
    db.flush()


def delete_slot(db: Session, user: User, task_id: int, slot_id: int, request_id: str | None = None) -> dict:
    task = _task_or_404_and_editable(db, task_id)
    slot = _slot_or_404(db, task, slot_id)
    code = slot.target_level_code
    info = {"slot_id": slot.id, "target_level_code": code, "edition_id": slot.edition_id, "copy_id": slot.copy_id}
    db.delete(slot)
    db.flush()
    _normalize_positions(db, task, code)
    state = reconcile_task(db, task)
    _refresh_task_status(db, task, state)
    record_audit(
        db,
        user.id,
        "shelf.rearrange.slot.update",
        "rearrange_task",
        task.id,
        after={"op": "delete", **info},
        request_id=request_id,
    )
    db.commit()
    db.refresh(task)
    return task_detail(db, task)


def reorder_slots(db: Session, user: User, task_id: int, payload: dict, request_id: str | None = None) -> dict:
    task = _task_or_404_and_editable(db, task_id)
    code = str(payload.get("target_level_code") or "").strip().upper()
    raw_ids = payload.get("slot_ids") or []
    try:
        ids = [int(x) for x in raw_ids]
    except (TypeError, ValueError):
        raise AppError(422, "VALIDATION_ERROR", "槽位顺序参数不正确")
    slots = list(
        db.scalars(
            select(RearrangeSlot).where(RearrangeSlot.task_id == task.id, RearrangeSlot.target_level_code == code)
        ).all()
    )
    if len(ids) != len(slots) or set(ids) != {s.id for s in slots}:
        raise AppError(422, "VALIDATION_ERROR", "槽位顺序必须包含该层全部位置")
    mapping = {s.id: s for s in slots}
    for idx, sid in enumerate(ids, start=1):
        mapping[sid].position = idx
    db.flush()
    state = reconcile_task(db, task)
    _refresh_task_status(db, task, state)
    record_audit(db, user.id, "shelf.rearrange.slot.update", "rearrange_task", task.id, after={"op": "reorder", "target_level_code": code, "slot_ids": ids}, request_id=request_id)
    db.commit()
    db.refresh(task)
    return task_detail(db, task)


def resolve_missing(
    db: Session, user: User, task_id: int, copy_id: int, payload: dict, request_id: str | None = None
) -> dict:
    task = _task_or_404_and_editable(db, task_id)
    expected = {int(e["copy_id"]): e for e in (task.expected_json or [])}
    if int(copy_id) not in expected:
        raise not_found("缺失复本不在本次应到清单中")
    copy = db.get(Copy, int(copy_id))
    if copy is None:
        raise not_found("复本不存在")
    action = str(payload.get("action") or "").strip()
    existing = db.scalar(
        select(RearrangeMissing).where(RearrangeMissing.task_id == task.id, RearrangeMissing.copy_id == copy.id)
    )
    if action == "clear":
        if existing is not None:
            db.delete(existing)
        state = reconcile_task(db, task)
        _refresh_task_status(db, task, state)
        record_audit(db, user.id, "shelf.rearrange.missing.resolve", "rearrange_task", task.id, after={"copy_id": copy.id, "action": "clear"}, request_id=request_id)
        db.commit()
        db.refresh(task)
        return task_detail(db, task)
    if action == "assign":
        slot_id = payload.get("slot_id")
        code = payload.get("target_level_code")
        other_slot = db.scalar(
            select(RearrangeSlot.id).where(
                RearrangeSlot.task_id == task.id, RearrangeSlot.copy_id == copy.id
            )
        )
        if other_slot is not None:
            raise conflict("COPY_ALREADY_ASSIGNED", "该复本已分配到其他位置，请先调整原位置", {"slot_id": other_slot})
        if slot_id is not None:
            slot = _slot_or_404(db, task, int(slot_id))
            if slot.copy_id is not None and slot.copy_id != copy.id:
                raise conflict("COPY_ALREADY_ASSIGNED", "该槽位已有复本，请先释放", {"slot_id": slot.id})
            slot.edition_id = copy.edition_id
            slot.copy_id = copy.id
            slot.source = "manual"
            slot.unknown_reason = ""
            db.flush()
        elif code:
            lv_code = str(code).strip().upper()
            levels = {lv["code"] for lv in _scope_levels(db, task)}
            if lv_code not in levels:
                raise AppError(422, "VALIDATION_ERROR", "目标层位不在本次整理范围内")
            max_pos = db.scalar(
                select(func.max(RearrangeSlot.position)).where(RearrangeSlot.task_id == task.id, RearrangeSlot.target_level_code == lv_code)
            ) or 0
            slot = RearrangeSlot(
                task_id=task.id,
                target_level_code=lv_code,
                photo_id=None,
                position=int(max_pos) + 1,
                spine_text="",
                edition_id=copy.edition_id,
                copy_id=copy.id,
                confidence=None,
                is_thin=False,
                source="manual",
                note="由缺失清单插入",
            )
            db.add(slot)
            db.flush()
            _normalize_positions(db, task, lv_code)
        else:
            raise AppError(422, "VALIDATION_ERROR", "请选择要放入的层位或槽位")
        if existing is not None:
            db.delete(existing)
        db.flush()
        state = reconcile_task(db, task)
        _refresh_task_status(db, task, state)
        record_audit(db, user.id, "shelf.rearrange.missing.resolve", "rearrange_task", task.id, after={"copy_id": copy.id, "action": "assign", "target_level_code": slot.target_level_code}, request_id=request_id)
        db.commit()
        db.refresh(task)
        return task_detail(db, task)
    if action in {"pending_location", "sold"}:
        # 若该复本已分配到槽位，先释放
        for s in db.scalars(select(RearrangeSlot).where(RearrangeSlot.task_id == task.id, RearrangeSlot.copy_id == copy.id)).all():
            s.copy_id = None
        if existing is None:
            existing = RearrangeMissing(task_id=task.id, copy_id=copy.id, resolution=action, resolved_by=user.id, resolved_at=utcnow())
            db.add(existing)
        else:
            existing.resolution = action
            existing.resolved_by = user.id
            existing.resolved_at = utcnow()
        db.flush()
        state = reconcile_task(db, task)
        _refresh_task_status(db, task, state)
        record_audit(db, user.id, "shelf.rearrange.missing.resolve", "rearrange_task", task.id, after={"copy_id": copy.id, "action": action}, request_id=request_id)
        db.commit()
        db.refresh(task)
        return task_detail(db, task)
    raise AppError(422, "VALIDATION_ERROR", "缺失处理动作不正确")


# ---------------------------------------------------------------------------
# 搜索
# ---------------------------------------------------------------------------
def search_editions(db: Session, task: RearrangeTask, q: str, mode: str = "all", limit: int = 20) -> dict:
    ensure_enabled()
    query = str(q or "").strip()
    limit = max(1, min(50, int(limit or 20)))
    expected_edition_ids = {int(e["edition_id"]) for e in (task.expected_json or [])}
    stmt = select(Edition).where(Edition.deleted_at.is_(None))
    if mode == "task":
        if not expected_edition_ids:
            return {"items": [], "mode": mode}
        stmt = stmt.where(Edition.id.in_(list(expected_edition_ids)))
    if query:
        like = f"%{query}%"
        stmt = stmt.where(or_(Edition.title.ilike(like), Edition.isbn13.ilike(like), Edition.raw_isbn.ilike(like)))
    stmt = stmt.order_by(Edition.id.desc()).limit(limit)
    editions = list(db.scalars(stmt).all())
    # 若按标题/ISBN 未搜到，可再按作者名补搜（简化：拉取候选后由前端搜索；这里只处理标题/ISBN）
    items = []
    for ed in editions:
        copies = db.scalars(
            select(Copy).where(Copy.edition_id == ed.id, Copy.status == COPY_ON_SHELF).order_by(Copy.shelf_level_code, Copy.shelf_order, Copy.id)
        ).all()
        items.append(
            {
                "id": ed.id,
                "title": ed.title or "",
                "author_text": _author_text_from_edition(ed),
                "isbn13": ed.isbn13,
                "volume_label": ed.volume_label,
                "publisher": ed.publisher,
                "in_task": ed.id in expected_edition_ids,
                "copies": [
                    {
                        "id": c.id,
                        "volume_label": c.volume_label,
                        "shelf_level_code": c.shelf_level_code,
                        "location_label": level_label(c.shelf_level_code, c.shelf_order),
                        "status": c.status,
                    }
                    for c in copies
                ],
            }
        )
    return {"items": items, "mode": mode, "query": query}


# ---------------------------------------------------------------------------
# 应用 / 撤销 / 取消
# ---------------------------------------------------------------------------
def _copy_snapshot_all(db: Session) -> list[dict]:
    copies = db.scalars(select(Copy).order_by(Copy.id)).all()
    return [
        {
            "id": c.id,
            "edition_id": c.edition_id,
            "volume_label": c.volume_label,
            "status": c.status,
            "shelf_level_code": c.shelf_level_code,
            "shelf_order": c.shelf_order,
            "last_location_code": c.last_location_code,
            "sold_at": _iso(c.sold_at),
            "sold_note": c.sold_note,
        }
        for c in copies
    ]


def _copy_compare_key(row: dict) -> tuple:
    return (
        row.get("edition_id"),
        row.get("volume_label"),
        row.get("status"),
        row.get("shelf_level_code"),
        row.get("shelf_order"),
        row.get("last_location_code"),
        row.get("sold_at"),
        row.get("sold_note"),
    )


def _restore_copies(db: Session, snapshot: list[dict]) -> None:
    """把 copies 表恢复到快照（仅用于撤销；先清空在架顺序避免唯一索引冲突）。"""
    for c in db.scalars(select(Copy)).all():
        if c.status == COPY_ON_SHELF:
            c.shelf_order = None
    db.flush()
    by_id = {int(r["id"]): r for r in snapshot}
    for c in db.scalars(select(Copy)).all():
        r = by_id.get(c.id)
        if r is None:
            continue
        c.edition_id = int(r["edition_id"])
        c.volume_label = r.get("volume_label")
        c.status = r["status"]
        c.shelf_level_code = r.get("shelf_level_code")
        c.shelf_order = r.get("shelf_order")
        c.last_location_code = r.get("last_location_code")
        c.sold_at = _parse_dt(r.get("sold_at"))
        c.sold_note = r.get("sold_note")
        c.updated_at = utcnow()
    db.flush()


def _write_level_photo_from_crop(db: Session, task: RearrangeTask, level_code: str) -> tuple[str | None, str | None]:
    """把某层主照片裁剪图写入 covers 作为新层位实拍；返回 (old_photo_path, new_photo_path)。"""
    level = db.scalar(select(ShelfLevel).where(ShelfLevel.code == level_code))
    if level is None:
        return None, None
    photo = db.scalar(
        select(RearrangePhoto)
        .where(RearrangePhoto.task_id == task.id, RearrangePhoto.target_level_code == level_code, RearrangePhoto.status == "recognized")
        .order_by(RearrangePhoto.sequence, RearrangePhoto.id)
        .limit(1)
    )
    if photo is None:
        return level.photo_path, level.photo_path
    src = photo_image_path(photo, "crop")
    if src is None or not src.exists():
        return level.photo_path, level.photo_path
    try:
        img = _validate_and_load_image(src.read_bytes())
    except AppError:
        return level.photo_path, level.photo_path
    old = level.photo_path
    safe_code = "".join(ch for ch in level.code if ch.isalnum() or ch in "-_")[:12] or "level"
    filename = f"level-{safe_code}-{uuid.uuid4().hex[:10]}.jpg"
    covers_dir = get_settings().covers_path
    covers_dir.mkdir(parents=True, exist_ok=True)
    (covers_dir / filename).write_bytes(_to_jpeg(img, MAX_COVER_SIDE, 86))
    level.photo_path = filename
    db.flush()
    return old, filename


def apply_task(db: Session, user: User, task_id: int, payload: dict | None = None, request_id: str | None = None) -> dict:
    payload = payload or {}
    update_level_photos = bool(payload.get("update_level_photos", True))
    task = _task_or_404_and_editable(db, task_id)
    state = reconcile_task(db, task)
    _refresh_task_status(db, task, state)
    if state["blockers"]:
        raise AppError(
            422,
            "REARRANGE_NOT_READY",
            "仍有未解决项，不能应用；请先完成所有待确认/缺失/冲突处理",
            {"blockers": state["blockers"][:50], "blocker_count": len(state["blockers"])},
        )
    slots = state["slots"]
    if not slots:
        raise AppError(422, "REARRANGE_NOT_READY", "没有可应用的槽位")
    expected: list[dict] = list(task.expected_json or [])
    expected_by_copy = {int(e["copy_id"]): e for e in expected}
    resolutions = {m.copy_id: m for m in db.scalars(select(RearrangeMissing).where(RearrangeMissing.task_id == task.id)).all()}
    target_levels = sorted({s.target_level_code for s in slots})
    existing_levels = {lv.code for lv in db.scalars(select(ShelfLevel)).all()}
    for code in target_levels:
        if code not in existing_levels:
            raise AppError(422, "REARRANGE_NOT_READY", f"目标层位 {code} 不存在，请取消任务后重试")
    # 复核应到快照与已分配复本当前状态
    current_expected = {c.id: c for c in db.scalars(select(Copy).where(Copy.id.in_(list(expected_by_copy)))).all()} if expected_by_copy else {}
    for cid, e in expected_by_copy.items():
        c = current_expected.get(cid)
        if (
            c is None
            or c.status != COPY_ON_SHELF
            or c.shelf_level_code != e.get("old_level")
            or c.shelf_order != e.get("old_order")
        ):
            raise conflict("REARRANGE_STALE", "馆藏自任务创建后发生变化，无法应用；请取消任务后重新开始", {"copy_id": cid})
    before_copies = _copy_snapshot_all(db)
    before_orders = {r["id"]: r.get("shelf_order") for r in before_copies}
    before_photo_paths: dict[str, str | None] = {}
    for code in target_levels:
        lv = db.scalar(select(ShelfLevel).where(ShelfLevel.code == code))
        before_photo_paths[code] = lv.photo_path if lv else None

    copies = {c.id: c for c in db.scalars(select(Copy)).all()}
    assigned: dict[int, tuple[str, int]] = {}
    for s in slots:
        if s.copy_id is None or s.edition_id is None:
            raise AppError(422, "REARRANGE_NOT_READY", "存在未解决槽位，无法应用")
        c = copies.get(s.copy_id)
        if c is None or c.edition_id != s.edition_id:
            raise AppError(422, "REARRANGE_NOT_READY", "存在无效复本分配，请刷新后重试")
        if s.copy_id in assigned:
            raise conflict("REARRANGE_STALE", "同一复本被分配到多个位置，请刷新重试", {"copy_id": s.copy_id})
        assigned[s.copy_id] = (s.target_level_code, s.position)
    resolved_copies = {cid: res.resolution for cid, res in resolutions.items() if cid in expected_by_copy and cid not in assigned}
    for cid in resolved_copies:
        if cid not in copies:
            raise AppError(422, "REARRANGE_NOT_READY", f"复本 #{cid} 不存在")
    # 目标层原有在架复本必须全部在 assigned 或 resolved 中
    for cid, c in copies.items():
        if c.status != COPY_ON_SHELF:
            continue
        if c.shelf_level_code in target_levels and cid not in assigned and cid not in resolved_copies:
            raise conflict("REARRANGE_STALE", "目标层存在未分配的在架复本，请刷新后重试", {"copy_id": cid})
    # 外部复本（不在应到）也被分配时，其当前层旧顺序用于压缩
    target_slot_orders: dict[str, list[int]] = {code: [] for code in target_levels}
    for s in slots:
        target_slot_orders[s.target_level_code].append(s.copy_id)
    now = utcnow()
    try:
        # 1) 清空所有在架顺序，避开唯一索引
        for c in copies.values():
            if c.status == COPY_ON_SHELF:
                c.shelf_order = None
        db.flush()
        # 2) 目标层槽位
        for code in target_levels:
            for pos, cid in enumerate(target_slot_orders[code], start=1):
                c = copies[cid]
                c.status = COPY_ON_SHELF
                c.shelf_level_code = code
                c.shelf_order = pos
                c.sold_at = None
                c.sold_note = None
                c.updated_at = now
                db.flush()
        # 3) 待定位 / 卖出
        for cid, resolution in resolved_copies.items():
            c = copies[cid]
            old_level = c.shelf_level_code
            c.shelf_level_code = None
            c.shelf_order = None
            c.updated_at = now
            if resolution == "pending_location":
                c.status = COPY_PENDING_LOCATION
                c.last_location_code = old_level
                c.sold_at = None
                c.sold_note = None
            else:
                c.status = COPY_SOLD
                c.last_location_code = old_level
                c.sold_at = now
                c.sold_note = "书架整理：未在照片中找到，标记已卖出"
            db.flush()
        # 4) 其余在架复本按原顺序压缩（非目标层；目标层应已全部处理）
        remaining_by_level: dict[str, list[Copy]] = defaultdict(list)
        for cid, c in copies.items():
            if c.status != COPY_ON_SHELF or c.shelf_level_code is None:
                continue
            if c.shelf_level_code in target_levels:
                if cid not in assigned:
                    raise conflict("REARRANGE_STALE", "目标层存在未分配复本，无法应用", {"copy_id": cid})
                continue
            remaining_by_level[c.shelf_level_code].append(c)
        for lv_code, group in remaining_by_level.items():
            group.sort(key=lambda c: (before_orders.get(c.id) if before_orders.get(c.id) is not None else 99999, c.id))
            for idx, c in enumerate(group, start=1):
                c.shelf_order = idx
                c.updated_at = now
            db.flush()
        # 5) 层位实拍更新
        after_photo_paths: dict[str, str | None] = {}
        for code in target_levels:
            if update_level_photos:
                old_p, new_p = _write_level_photo_from_crop(db, task, code)
                after_photo_paths[code] = new_p
            else:
                lv = db.scalar(select(ShelfLevel).where(ShelfLevel.code == code))
                after_photo_paths[code] = lv.photo_path if lv else None
        db.flush()
        # 6) 统计
        cross_shelf = 0
        cross_level = 0
        for cid, (code, _pos) in assigned.items():
            old = expected_by_copy.get(cid)
            old_level = old.get("old_level") if old else (next((r.get("shelf_level_code") for r in before_copies if r["id"] == cid), None))
            if old_level and old_level != code:
                cross_level += 1
                if old_level[0:1] != code[0:1]:
                    cross_shelf += 1
        after_copies = _copy_snapshot_all(db)
        summary = {
            "expected_count": len(expected),
            "target_levels": target_levels,
            "slot_count": len(slots),
            "moved_copies": len(assigned),
            "cross_level_count": cross_level,
            "cross_shelf_count": cross_shelf,
            "pending_location_count": sum(1 for r in resolved_copies.values() if r == "pending_location"),
            "sold_count": sum(1 for r in resolved_copies.values() if r == "sold"),
            "update_level_photos": update_level_photos,
            "usage": task.usage_json or {},
        }
        task.status = "applied"
        task.applied_by = user.id
        task.applied_at = now
        task.before_copies_json = before_copies
        task.after_copies_json = after_copies
        task.before_photos_json = before_photo_paths
        task.after_photos_json = after_photo_paths
        task.summary_json = summary
        task.updated_at = now
        record_audit(
            db,
            user.id,
            "shelf.rearrange.apply",
            "rearrange_task",
            task.id,
            before={"scope_label": task.scope_label, "expected_count": task.expected_count},
            after={**summary, "before_photos": before_photo_paths, "after_photos": after_photo_paths},
            request_id=request_id,
        )
        db.commit()
    except AppError:
        db.rollback()
        raise
    except Exception:
        db.rollback()
        raise
    db.refresh(task)
    return task_detail(db, task)


def undo_task(db: Session, user: User, task_id: int, request_id: str | None = None) -> dict:
    task = _task_or_404(db, task_id)
    if task.status != "applied":
        raise conflict("REARRANGE_NOT_UNDOABLE", "仅已应用的整理任务可以撤销", {"status": task.status})
    if not task.before_copies_json or not task.after_copies_json:
        raise conflict("REARRANGE_NOT_UNDOABLE", "该任务没有可用的撤销快照")
    current = _copy_snapshot_all(db)
    after = task.after_copies_json or []
    if len(current) != len(after):
        raise conflict("REARRANGE_UNDO_BLOCKED", "应用后馆藏复本数量发生变化，不能自动撤销；如需回退请手动调整", {"current": len(current), "snapshot": len(after)})
    before_by_id = {int(r["id"]): r for r in after}
    changed = []
    for r in current:
        old = before_by_id.get(int(r["id"]))
        if old is None or _copy_compare_key(r) != _copy_compare_key(old):
            changed.append(int(r["id"]))
    if changed:
        raise conflict(
            "REARRANGE_UNDO_BLOCKED",
            f"应用后有 {len(changed)} 册复本被修改（移动/卖出/加复本/改标签等），不能自动撤销；请先处理这些变更",
            {"copy_ids": changed[:30], "count": len(changed)},
        )
    try:
        _restore_copies(db, task.before_copies_json or [])
        before_photos = task.before_photos_json or {}
        after_photos = task.after_photos_json or {}
        for code, path in before_photos.items():
            lv = db.scalar(select(ShelfLevel).where(ShelfLevel.code == code))
            if lv is not None:
                lv.photo_path = path
        # 新写入的层位照片文件保留（不删除，避免误删仍被引用的文件）；撤销后可能成为未引用文件
        task.status = "undone"
        task.undone_by = user.id
        task.undone_at = utcnow()
        task.updated_at = utcnow()
        record_audit(
            db,
            user.id,
            "shelf.rearrange.undo",
            "rearrange_task",
            task.id,
            before={"scope_label": task.scope_label, "applied_at": _iso(task.applied_at)},
            after={"restored_copies": len(task.before_copies_json or []), "restored_photos": before_photos, "new_photos_kept": after_photos},
            request_id=request_id,
        )
        db.commit()
    except Exception:
        db.rollback()
        raise
    db.refresh(task)
    return task_detail(db, task)


def cancel_task(db: Session, user: User, task_id: int, request_id: str | None = None) -> dict:
    task = _task_or_404(db, task_id)
    if task.status not in TASK_EDITABLE:
        raise conflict("REARRANGE_NOT_CANCELABLE", "该整理任务已结束，不能取消", {"status": task.status})
    task.status = "canceled"
    task.canceled_by = user.id
    task.canceled_at = utcnow()
    task.updated_at = utcnow()
    record_audit(
        db,
        user.id,
        "shelf.rearrange.cancel",
        "rearrange_task",
        task.id,
        before={"scope_label": task.scope_label, "expected_count": task.expected_count},
        after={"status": "canceled"},
        request_id=request_id,
    )
    db.commit()
    db.refresh(task)
    return task_detail(db, task)


# ---------------------------------------------------------------------------
# 序列化
# ---------------------------------------------------------------------------
def _serialize_task_core(db: Session, task: RearrangeTask, *, active: bool, state: dict | None = None) -> dict:
    users = {u.id: u.display_name for u in db.scalars(select(User)).all()}
    photos = list(db.scalars(select(RearrangePhoto).where(RearrangePhoto.task_id == task.id).order_by(RearrangePhoto.target_level_code, RearrangePhoto.sequence, RearrangePhoto.id)).all())
    slots = list(db.scalars(select(RearrangeSlot).where(RearrangeSlot.task_id == task.id).order_by(RearrangeSlot.target_level_code, RearrangeSlot.position, RearrangeSlot.id)).all())
    expected = list(task.expected_json or [])
    expected_by_copy = {int(e["copy_id"]): e for e in expected}
    missing = []
    blockers = []
    if active:
        st = state or reconcile_task(db, task)
        missing = st["missing"]
        blockers = st["blockers"]
    else:
        resolutions = {m.copy_id: m for m in db.scalars(select(RearrangeMissing).where(RearrangeMissing.task_id == task.id)).all()}
        assigned_ids = {s.copy_id for s in slots if s.copy_id is not None}
        for e in expected:
            cid = int(e["copy_id"])
            if cid in assigned_ids:
                continue
            res = resolutions.get(cid)
            missing.append(
                {
                    "copy_id": cid,
                    "edition_id": int(e["edition_id"]),
                    "title": e.get("title"),
                    "authors": e.get("authors") or [],
                    "author_text": e.get("author_text") or _author_text(e),
                    "isbn13": e.get("isbn13"),
                    "volume_label": e.get("volume_label"),
                    "old_level": e.get("old_level"),
                    "old_order": e.get("old_order"),
                    "resolution": res.resolution if res else None,
                    "unresolved": res is None and task.status not in {"applied", "undone", "canceled"},
                }
            )
    # 书目/复本信息
    edition_ids = {s.edition_id for s in slots if s.edition_id is not None}
    editions = {e.id: e for e in db.scalars(select(Edition).where(Edition.id.in_(list(edition_ids)))).all()} if edition_ids else {}
    copy_ids = {s.copy_id for s in slots if s.copy_id is not None}
    copies = {c.id: c for c in db.scalars(select(Copy).where(Copy.id.in_(list(copy_ids)))).all()} if copy_ids else {}
    levels_meta = {lv["code"]: lv for lv in _scope_levels(db, task)}
    photo_items = []
    for p in photos:
        photo_items.append(
            {
                "id": p.id,
                "target_level_code": p.target_level_code,
                "sequence": p.sequence,
                "status": p.status,
                "error": p.error,
                "width": p.width,
                "height": p.height,
                "cropped": bool(p.crop_path),
                "crop": p.crop_json,
                "image_url": f"/api/rearrange/tasks/{task.id}/photos/{p.id}/image?kind={'crop' if p.crop_path else 'original'}",
                "original_url": f"/api/rearrange/tasks/{task.id}/photos/{p.id}/image?kind=original",
                "books_count": len((p.result_json or {}).get("books") or []),
                "notes": (p.result_json or {}).get("notes") or "",
            }
        )
    slot_items = []
    for s in slots:
        ed = editions.get(s.edition_id) if s.edition_id else None
        cp = copies.get(s.copy_id) if s.copy_id else None
        current_loc = f"{cp.shelf_level_code} · 左起第 {cp.shelf_order} 本" if cp and cp.shelf_level_code else (level_label(cp.shelf_level_code, cp.shelf_order) if cp else None)
        target_loc = f"{s.target_level_code} · 第 {s.position} 位"
        issue = None
        if s.edition_id is None:
            issue = "unresolved"
        elif s.copy_id is None:
            issue = "copy_shortage"
        slot_items.append(
            {
                "id": s.id,
                "target_level_code": s.target_level_code,
                "position": s.position,
                "photo_id": s.photo_id,
                "bbox": s.bbox_json,
                "spine_text": s.spine_text,
                "confidence": s.confidence,
                "is_thin": s.is_thin,
                "unknown_reason": s.unknown_reason,
                "source": s.source,
                "note": s.note,
                "suggested_edition_id": s.suggested_edition_id,
                "edition_id": s.edition_id,
                "copy_id": s.copy_id,
                "edition": (
                    {
                        "id": ed.id,
                        "title": ed.title,
                        "author_text": _author_text_from_edition(ed),
                        "isbn13": ed.isbn13,
                        "volume_label": ed.volume_label,
                    }
                    if ed
                    else None
                ),
                "copy": (
                    {
                        "id": cp.id,
                        "volume_label": cp.volume_label,
                        "status": cp.status,
                        "shelf_level_code": cp.shelf_level_code,
                        "shelf_order": cp.shelf_order,
                        "last_location_code": cp.last_location_code,
                        "location_label": level_label(cp.shelf_level_code, cp.shelf_order) if cp.shelf_level_code else None,
                    }
                    if cp
                    else None
                ),
                "current_location": current_loc,
                "target_location": target_loc,
                "issue": issue,
            }
        )
    slots_by_level: dict[str, list[dict]] = defaultdict(list)
    for s in slot_items:
        slots_by_level[s["target_level_code"]].append(s)
    photos_by_level: dict[str, list[dict]] = defaultdict(list)
    for p in photo_items:
        photos_by_level[p["target_level_code"]].append(p)
    old_by_level: dict[str, int] = defaultdict(int)
    for e in expected:
        old_by_level[e.get("old_level") or ""] += 1
    levels = []
    for code, meta in levels_meta.items():
        lv_slots = slots_by_level.get(code, [])
        lv_photos = photos_by_level.get(code, [])
        levels.append(
            {
                **meta,
                "old_count": old_by_level.get(code, 0),
                "photos": lv_photos,
                "slots": lv_slots,
                "slot_count": len(lv_slots),
                "unresolved_count": sum(1 for s in lv_slots if s["issue"]),
                "has_photo": len(lv_photos) > 0,
                "has_recognized_photo": any(p["status"] == "recognized" for p in lv_photos),
                "is_target": len(lv_photos) > 0 or len(lv_slots) > 0,
            }
        )
    usage = task.usage_json or {}
    settings = get_settings()
    cost = float(usage.get("cost_cny") or 0)
    can_apply = bool(active and not blockers and photo_items and slot_items)
    return {
        "id": task.id,
        "status": task.status,
        "scope_type": task.scope_type,
        "scope": task.scope_json or {},
        "scope_label": task.scope_label,
        "expected_count": task.expected_count,
        "expected_editions": len({int(e["edition_id"]) for e in expected}),
        "created_by_name": users.get(task.created_by, "—"),
        "created_at": task.created_at,
        "updated_at": task.updated_at,
        "applied_by_name": users.get(task.applied_by, "—") if task.applied_by else None,
        "applied_at": task.applied_at,
        "undone_at": task.undone_at,
        "canceled_at": task.canceled_at,
        "can_apply": can_apply,
        "can_edit": task.status in TASK_EDITABLE,
        "is_active": active,
        "blockers": blockers,
        "blocker_count": len(blockers),
        "missing": missing,
        "missing_count": len(missing),
        "unresolved_missing_count": sum(1 for m in missing if m.get("unresolved")),
        "photos": photo_items,
        "slots": slot_items,
        "levels": levels,
        "slot_count": len(slot_items),
        "photo_count": len(photo_items),
        "unresolved_slot_count": sum(1 for s in slot_items if s["issue"] is not None),
        "usage": usage,
        "cost_soft_cap_cny": settings.rearrange_cost_soft_cap_cny,
        "over_cost_soft_cap": cost > settings.rearrange_cost_soft_cap_cny,
        "summary": task.summary_json or {},
    }


def task_detail(db: Session, task: RearrangeTask, *, commit_state: bool = False) -> dict:
    ensure_enabled()
    active = task.status in TASK_EDITABLE
    state = None
    if active:
        state = reconcile_task(db, task)
        if commit_state:
            db.commit()
            db.refresh(task)
            state = reconcile_task(db, task)
    return _serialize_task_core(db, task, active=active, state=state)


def get_task(db: Session, task_id: int) -> dict:
    ensure_enabled()
    task = _task_or_404(db, task_id)
    return task_detail(db, task)


def photo_file(db: Session, task_id: int, photo_id: int, kind: str) -> tuple[Path, str]:
    ensure_enabled()
    task = _task_or_404(db, task_id)
    photo = _photo_or_404(db, task, photo_id)
    path = photo_image_path(photo, "original" if kind == "original" else "crop")
    if path is None or not path.exists():
        raise not_found("照片文件不存在")
    cache = "private, max-age=300"
    return path, cache
