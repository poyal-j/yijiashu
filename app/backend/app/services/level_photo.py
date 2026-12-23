"""V1.1 层位实拍照片：上传 / 查看 / 移除。

- 存放在 data/covers/ 下，文件名 `level-{层位代码}-{随机}.jpg`（复用 covers 目录的备份/恢复覆盖，
  不会与书目封面冲突：书目封面按 edition id 读取，层位照片走独立 API）；
- 仅接受真实图片（Pillow 校验 + 解码），自动处理 EXIF 方向、转 RGB、最长边 ≤1800、去 EXIF、压缩 JPEG；
- 每层最多一张；上传/更换时删除旧文件；删除时清空 photo_path 并删文件；
- 写审计 level.photo.upload / level.photo.delete（归入历史“书架”分类）。
"""
from __future__ import annotations

from io import BytesIO
from pathlib import Path
from uuid import uuid4

from PIL import Image, ImageOps, UnidentifiedImageError
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import get_settings
from ..errors import AppError, not_found
from ..models import ShelfLevel, User
from .audit import record_audit

ALLOWED_FORMATS = {"JPEG", "PNG", "WEBP"}
MAX_SIDE = 1800


def level_photo_filename(level: ShelfLevel) -> str | None:
    name = str(level.photo_path or "").strip()
    if not name:
        return None
    # 只允许 covers 目录下的文件名，避免路径穿越
    safe = Path(name).name
    return safe or None


def level_photo_url(level: ShelfLevel) -> str | None:
    name = level_photo_filename(level)
    if not name:
        return None
    stem = name.rsplit(".", 1)[0]
    digest = stem.rsplit("-", 1)[-1] if "-" in stem else ""
    return f"/api/shelves/levels/{level.code}/photo" + (f"?v={digest}" if digest else "")


def level_photo_path(level: ShelfLevel) -> Path | None:
    name = level_photo_filename(level)
    if not name:
        return None
    return get_settings().covers_path / name


def _level_or_404(db: Session, code: str) -> ShelfLevel:
    normalized = str(code or "").strip().upper()
    level = db.scalar(select(ShelfLevel).where(ShelfLevel.code == normalized))
    if level is None:
        raise not_found("架位不存在")
    return level


def _process_image(data: bytes) -> bytes:
    if not data:
        raise AppError(422, "INVALID_LEVEL_PHOTO", "图片为空，请重新选择")
    try:
        image = Image.open(BytesIO(data))
        fmt = (image.format or "").upper()
        image.load()
    except (UnidentifiedImageError, OSError, ValueError):
        raise AppError(422, "INVALID_LEVEL_PHOTO", "请选择真实的 JPG/PNG/WebP 图片")
    if fmt not in ALLOWED_FORMATS:
        raise AppError(422, "INVALID_LEVEL_PHOTO", "仅支持 JPG/PNG/WebP 图片")
    try:
        image = ImageOps.exif_transpose(image)
        if image.mode in ("RGBA", "LA") or (image.mode == "P" and "transparency" in image.info):
            rgba = image.convert("RGBA")
            background = Image.new("RGB", rgba.size, (255, 255, 255))
            background.paste(rgba, mask=rgba.split()[-1])
            image = background
        else:
            image = image.convert("RGB")
        image.thumbnail((MAX_SIDE, MAX_SIDE), Image.Resampling.LANCZOS)
        out = BytesIO()
        image.save(out, format="JPEG", quality=85, optimize=True)
        return out.getvalue()
    except AppError:
        raise
    except Exception:  # noqa: BLE001 - 图片处理失败统一提示
        raise AppError(422, "INVALID_LEVEL_PHOTO", "图片处理失败，请换一张 JPG/PNG 图片")


def save_level_photo(
    db: Session, user: User, code: str, data: bytes, *, request_id: str | None = None
) -> dict:
    level = _level_or_404(db, code)
    processed = _process_image(data)
    covers_dir = get_settings().covers_path
    covers_dir.mkdir(parents=True, exist_ok=True)
    safe_code = "".join(ch for ch in level.code if ch.isalnum() or ch in "-_")[:12] or "level"
    filename = f"level-{safe_code}-{uuid4().hex[:10]}.jpg"
    target = covers_dir / filename
    old = level_photo_path(level)
    target.write_bytes(processed)
    level.photo_path = filename
    db.flush()
    record_audit(
        db,
        user.id,
        "level.photo.upload",
        "shelf_level",
        level.id,
        before={"photo_path": old.name if old else None},
        after={"photo_path": filename, "code": level.code, "size_bytes": len(processed)},
        request_id=request_id,
    )
    db.commit()
    if old is not None and old != target:
        try:
            old.unlink(missing_ok=True)
        except Exception:  # pragma: no cover - 旧文件清理失败不影响新照片
            pass
    return {"photo_path": filename, "photo_url": level_photo_url(level)}


def delete_level_photo(db: Session, user: User, code: str, *, request_id: str | None = None) -> dict:
    level = _level_or_404(db, code)
    old = level_photo_path(level)
    before = level.photo_path
    if not before:
        # 幂等：本层本来就没有照片，不写审计/不改数据
        return {"photo_path": None, "photo_url": None}
    level.photo_path = None
    db.flush()
    record_audit(
        db,
        user.id,
        "level.photo.delete",
        "shelf_level",
        level.id,
        before={"photo_path": before},
        after={"photo_path": None, "code": level.code},
        request_id=request_id,
    )
    db.commit()
    if old is not None:
        try:
            old.unlink(missing_ok=True)
        except Exception:  # pragma: no cover
            pass
    return {"photo_path": None, "photo_url": None}
