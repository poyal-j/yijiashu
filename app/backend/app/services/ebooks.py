"""电子书：上传校验、安全存储、鉴权读取、删除、状态与补全清单（V1.0 补齐）。

约定（见 app/docs/V1.0-补齐-接口与页面契约.md 第 3 节）：
- 仅接受 PDF / EPUB；同时校验扩展名与文件头（PDF `%PDF-`；EPUB 为 ZIP 且含
  `mimetype=application/epub+zip`），大小不超过 `EBOOK_MAX_BYTES`；
- 文件以安全随机名保存在 `data/ebooks/`，绝不使用用户文件名作为存储路径；
- 同一书目相同 sha256 判重（409 `DUPLICATE_EBOOK`）；
- 文件只经登录鉴权接口读取，不通过静态目录暴露；
- 所有修改写审计：`ebook.upload` / `ebook.delete` / `ebook.status`。
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import secrets
import zipfile
from datetime import timezone
from pathlib import Path
from typing import BinaryIO

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from ..config import get_settings
from ..constants import EBOOK_STATUSES
from ..db import utcnow
from ..errors import AppError, conflict, not_found
from ..models import (
    Category,
    EbookFile,
    Edition,
    EditionContributor,
    EditionTag,
    User,
)
from .audit import record_audit
from .serializers import book_list_item, edition_detail, ebook_dict

logger = logging.getLogger("yijiashu.ebooks")

EBOOK_FORMATS: dict[str, str] = {
    "pdf": "application/pdf",
    "epub": "application/epub+zip",
}
# 补全清单排序：重点优先 → 待补充(wanted) → 暂无(missing) → 其他版本 → 已有 → 无需补充
_EBOOK_STATUS_ORDER: dict[str, int] = {
    "wanted": 0,
    "missing": 1,
    "other_edition": 2,
    "have": 3,
    "not_needed": 4,
}
_CHUNK_SIZE = 1024 * 1024
_MAX_FILENAME_LEN = 180
_UNSAFE_NAME_CHARS = re.compile(r'[\x00-\x1f\x7f/\\:*?"<>|]')
# WHATWG 表单规范：浏览器 multipart 文件名只转义 " / CR / LF（%22 / %0D / %0A），先还原再统一清洗
_BROWSER_FILENAME_ESCAPES = re.compile(r"%(22|0[aAdD])")
_DEFAULT_EBOOK_MAX_BYTES = 300 * 1024 * 1024


# ---------------------------------------------------------------------------
# 通用辅助
# ---------------------------------------------------------------------------
def _human_size(num_bytes: int) -> str:
    if num_bytes >= 1024 * 1024:
        mb = num_bytes / (1024 * 1024)
        text = f"{mb:.0f}" if abs(mb - round(mb)) < 1e-9 else f"{mb:.1f}"
        return f"{text}MB"
    if num_bytes >= 1024:
        return f"{num_bytes / 1024:.0f}KB"
    return f"{num_bytes} 字节"


def _get_edition_or_404(db: Session, edition_id: int) -> Edition:
    edition = db.get(Edition, edition_id)
    if edition is None or edition.deleted_at is not None:
        raise not_found("书目不存在")
    return edition


def _display_names(db: Session, user_ids: set[int]) -> dict[int, str]:
    ids = {uid for uid in user_ids if uid is not None}
    if not ids:
        return {}
    rows = db.execute(select(User.id, User.display_name).where(User.id.in_(ids))).all()
    return {int(row[0]): row[1] for row in rows}


def _clean_upload_filename(raw: str | None) -> str:
    """只保留文件名本身：剥离路径、控制字符与危险字符（仅用于展示，不用于存储路径）。"""
    text = str(raw or "").replace("\\", "/")
    name = text.rsplit("/", 1)[-1]
    # 还原浏览器规范转义的引号/换行（%22/%0D/%0A），随后与其它危险字符一并替换为下划线
    name = _BROWSER_FILENAME_ESCAPES.sub(
        lambda m: {'22': '"', '0a': "\n", '0d': "\r"}[m.group(1).lower()],
        name,
    )
    name = _UNSAFE_NAME_CHARS.sub("_", name)
    return name.strip().rstrip(". ")


def _detect_format(name: str) -> tuple[str, str] | None:
    lower = name.lower()
    if lower.endswith(".pdf"):
        return "pdf", EBOOK_FORMATS["pdf"]
    if lower.endswith(".epub"):
        return "epub", EBOOK_FORMATS["epub"]
    return None


def _truncate_filename(name: str, fmt: str) -> str:
    ext = f".{fmt}"
    if len(name) <= _MAX_FILENAME_LEN:
        return name
    stem = name[: -len(ext)] if name.lower().endswith(ext) else name
    return stem[: _MAX_FILENAME_LEN - len(ext)].rstrip(" .") + ext


def _normalize_upload_name(raw: str | None) -> tuple[str, str, str]:
    """校验扩展名并归一化展示文件名；返回 (filename, format, mime)。"""
    cleaned = _clean_upload_filename(raw)
    detected = _detect_format(cleaned)
    if detected is None:
        raise AppError(
            422,
            "INVALID_EBOOK_FILE",
            "仅支持上传 PDF 或 EPUB 格式的电子书，请检查文件扩展名",
            {"filename": raw},
        )
    fmt, mime = detected
    stem = cleaned[: -(len(fmt) + 1)].strip(" .")
    display_name = f"ebook.{fmt}" if not stem else _truncate_filename(cleaned, fmt)
    return display_name, fmt, mime


def _validate_ebook_content(path: Path, fmt: str) -> None:
    """校验文件真实内容（不信任扩展名 / 客户端 Content-Type）。"""
    if fmt == "pdf":
        with path.open("rb") as fh:
            head = fh.read(5)
        if head != b"%PDF-":
            raise AppError(
                422,
                "INVALID_EBOOK_FILE",
                "PDF 文件校验失败：文件内容不是有效的 PDF 文件",
                {"format": "pdf"},
            )
        return

    # EPUB：必须是 ZIP 容器，且 mimetype 条目内容为 application/epub+zip
    if not zipfile.is_zipfile(path):
        raise AppError(
            422,
            "INVALID_EBOOK_FILE",
            "EPUB 文件校验失败：文件内容不是有效的 EPUB（ZIP）容器",
            {"format": "epub"},
        )
    try:
        with zipfile.ZipFile(path) as zf:
            try:
                info = zf.getinfo("mimetype")
            except KeyError:
                raise AppError(
                    422,
                    "INVALID_EBOOK_FILE",
                    "EPUB 文件校验失败：缺少 mimetype 声明",
                    {"format": "epub"},
                )
            # 防压缩炸弹/加密条目：mimetype 必须是小而可读的明文条目
            if info.file_size > 256 or (info.flag_bits & 0x1):
                raise AppError(
                    422,
                    "INVALID_EBOOK_FILE",
                    "EPUB 文件校验失败：mimetype 声明无效",
                    {"format": "epub"},
                )
            declared = zf.read("mimetype").strip()
    except AppError:
        raise
    except (zipfile.BadZipFile, OSError, RuntimeError, ValueError, EOFError) as exc:
        raise AppError(
            422,
            "INVALID_EBOOK_FILE",
            "EPUB 文件校验失败：压缩包损坏或无法读取",
            {"format": "epub"},
        ) from exc
    if declared != b"application/epub+zip":
        raise AppError(
            422,
            "INVALID_EBOOK_FILE",
            "EPUB 文件校验失败：mimetype 不是 application/epub+zip",
            {"format": "epub"},
        )


def _stored_path(stored_name: str | None) -> Path | None:
    """把数据库中保存的随机文件名解析为 ebooks 目录内的安全路径。"""
    name = Path(str(stored_name or "")).name
    if not name or name in {".", ".."}:
        return None
    root = get_settings().ebooks_path.resolve()
    candidate = (root / name).resolve()
    if candidate.parent != root:
        return None
    return candidate


def _unlink_quiet(path: Path | None) -> None:
    if path is None:
        return
    try:
        path.unlink(missing_ok=True)
    except OSError:
        logger.warning("ebook file cleanup failed: %s", path.name)


def _new_stored_name(db: Session, root: Path, fmt: str) -> str:
    for _ in range(5):
        name = f"eb_{secrets.token_hex(16)}.{fmt}"
        if (root / name).exists():
            continue
        if db.scalar(select(EbookFile.id).where(EbookFile.stored_name == name)) is not None:
            continue
        return name
    raise AppError(500, "INTERNAL_ERROR", "无法生成电子书存储文件名，请稍后重试")


def _count_files(db: Session, edition_id: int, *, exclude_id: int | None = None) -> int:
    query = select(func.count(EbookFile.id)).where(EbookFile.edition_id == edition_id)
    if exclude_id is not None:
        query = query.where(EbookFile.id != exclude_id)
    return int(db.scalar(query) or 0)


# ---------------------------------------------------------------------------
# 上传
# ---------------------------------------------------------------------------
def upload_ebook(
    db: Session,
    user: User,
    edition_id: int,
    stream: BinaryIO,
    filename: str | None,
    *,
    request_id: str | None = None,
) -> dict:
    """上传 PDF/EPUB 电子书并关联到书目；返回 {ebook, edition}。

    文件先流式写入 `data/ebooks/` 下的临时文件，同时计算大小与 sha256；校验通过后
    以随机名原子落盘。失败时清理临时/最终文件，不留下半成品。
    """
    edition = _get_edition_or_404(db, edition_id)
    display_name, fmt, mime = _normalize_upload_name(filename)

    settings = get_settings()
    max_bytes = int(getattr(settings, "ebook_max_bytes", _DEFAULT_EBOOK_MAX_BYTES))
    root = settings.ebooks_path
    root.mkdir(parents=True, exist_ok=True)

    tmp_path: Path | None = root / f".upload-{secrets.token_hex(12)}.part"
    final_path: Path | None = None
    committed = False
    digest = hashlib.sha256()
    size = 0

    try:
        try:
            stream.seek(0)
        except Exception:
            pass
        with tmp_path.open("wb") as out:
            while True:
                chunk = stream.read(_CHUNK_SIZE)
                if not chunk:
                    break
                size += len(chunk)
                if size > max_bytes:
                    raise AppError(
                        422,
                        "EBOOK_TOO_LARGE",
                        f"电子书文件不能超过 {_human_size(max_bytes)}，请压缩后重试",
                        {"max_bytes": max_bytes, "filename": display_name},
                    )
                digest.update(chunk)
                out.write(chunk)

        if size <= 0:
            raise AppError(422, "INVALID_EBOOK_FILE", "电子书文件为空，请重新选择文件")

        # 只有内容校验通过后才进入查重与落库
        _validate_ebook_content(tmp_path, fmt)
        sha256 = digest.hexdigest()

        existing = db.scalar(
            select(EbookFile).where(EbookFile.edition_id == edition.id, EbookFile.sha256 == sha256)
        )
        if existing is not None:
            raise conflict(
                "DUPLICATE_EBOOK",
                f"该书目已上传过相同的电子书文件（{existing.filename}），无需重复上传",
                {
                    "edition_id": edition.id,
                    "ebook_id": existing.id,
                    "filename": existing.filename,
                    "sha256": sha256,
                },
            )

        stored_name = _new_stored_name(db, root, fmt)
        final_path = root / stored_name
        os.replace(tmp_path, final_path)
        tmp_path = None

        before_status = edition.ebook_status
        ebook = EbookFile(
            edition_id=edition.id,
            filename=display_name,
            stored_name=stored_name,
            format=fmt,
            mime=mime,
            size_bytes=size,
            sha256=sha256,
            uploaded_by=user.id,
        )
        db.add(ebook)
        edition.ebook_status = "have"
        edition.updated_at = utcnow()
        try:
            db.flush()
            record_audit(
                db,
                user.id,
                "ebook.upload",
                "ebook",
                ebook.id,
                before={"edition_id": edition.id, "ebook_status": before_status},
                after={
                    "edition_id": edition.id,
                    "title": edition.title,
                    "ebook_id": ebook.id,
                    "filename": display_name,
                    "format": fmt,
                    "mime": mime,
                    "size_bytes": size,
                    "sha256": sha256,
                    "ebook_status": "have",
                },
                request_id=request_id,
            )
            db.commit()
            committed = True
            # 同会话内若已加载过 ebooks 关系，确保返回的 edition.ebooks 包含新文件
            db.expire(edition, ["ebooks"])
        except IntegrityError as exc:
            db.rollback()
            duplicate = db.scalar(
                select(EbookFile).where(EbookFile.edition_id == edition_id, EbookFile.sha256 == sha256)
            )
            if duplicate is not None:
                raise conflict(
                    "DUPLICATE_EBOOK",
                    f"该书目已上传过相同的电子书文件（{duplicate.filename}），无需重复上传",
                    {
                        "edition_id": edition_id,
                        "ebook_id": duplicate.id,
                        "filename": duplicate.filename,
                        "sha256": sha256,
                    },
                ) from exc
            raise
        except Exception:
            db.rollback()
            raise
    finally:
        if tmp_path is not None:
            _unlink_quiet(tmp_path)
        if final_path is not None and not committed:
            _unlink_quiet(final_path)

    fresh = db.get(Edition, edition_id)
    return {
        "ebook": ebook_dict(ebook, uploaded_by_name=user.display_name),
        "edition": edition_detail(db, fresh),
    }


# ---------------------------------------------------------------------------
# 读取与删除
# ---------------------------------------------------------------------------
def get_ebook_or_404(db: Session, ebook_id: int) -> EbookFile:
    ebook = db.get(EbookFile, ebook_id)
    if ebook is None:
        raise not_found("电子书不存在")
    return ebook


def ebook_media_type(ebook: EbookFile) -> str:
    fmt = (ebook.format or "").lower()
    if fmt in EBOOK_FORMATS:
        return EBOOK_FORMATS[fmt]
    mime = (ebook.mime or "").lower()
    if mime in EBOOK_FORMATS.values():
        return mime
    return "application/octet-stream"


def ebook_file_path(ebook: EbookFile) -> Path | None:
    path = _stored_path(ebook.stored_name)
    if path is None or not path.is_file():
        return None
    return path


def safe_download_filename(ebook: EbookFile) -> str:
    """响应头中使用的安全展示文件名（实际存储名永远不可达）。"""
    fmt = (ebook.format or "").lower()
    if fmt not in EBOOK_FORMATS:
        fmt = "pdf"
    name = _clean_upload_filename(ebook.filename) or f"ebook.{fmt}"
    if not name.lower().endswith(f".{fmt}"):
        name = f"{name}.{fmt}"
    return _truncate_filename(name, fmt)


def delete_ebook(
    db: Session,
    user: User,
    ebook_id: int,
    *,
    request_id: str | None = None,
) -> dict:
    """删除电子书文件与记录；若书目已无文件且状态为 have，则回退为 missing。"""
    ebook = get_ebook_or_404(db, ebook_id)
    edition = db.get(Edition, ebook.edition_id)
    if edition is None:
        raise not_found("书目不存在")

    edition_id = edition.id
    ebook_ref = {
        "ebook_id": ebook.id,
        "filename": ebook.filename,
        "format": ebook.format,
        "size_bytes": ebook.size_bytes,
    }
    before_status = edition.ebook_status
    remaining = _count_files(db, edition.id, exclude_id=ebook.id)
    new_status = before_status
    if remaining == 0 and before_status == "have":
        new_status = "missing"
        edition.ebook_status = "missing"
    edition.updated_at = utcnow()

    stored_path = _stored_path(ebook.stored_name)
    db.delete(ebook)
    record_audit(
        db,
        user.id,
        "ebook.delete",
        "ebook",
        ebook_ref["ebook_id"],
        before={**ebook_ref, "edition_id": edition.id, "ebook_status": before_status},
        after={
            **ebook_ref,
            "edition_id": edition.id,
            "title": edition.title,
            "ebook_status": new_status,
            "remaining_files": remaining,
        },
        request_id=request_id,
    )
    db.commit()
    db.expire(edition, ["ebooks"])
    # 数据库提交成功后再清理物理文件；失败仅遗留无主文件，不影响记录一致性
    _unlink_quiet(stored_path)
    return {"edition": edition_detail(db, db.get(Edition, edition_id))}


# ---------------------------------------------------------------------------
# 电子版状态
# ---------------------------------------------------------------------------
def set_ebook_status(
    db: Session,
    user: User,
    edition_id: int,
    ebook_status: str | None,
    *,
    request_id: str | None = None,
) -> dict:
    """PATCH 电子版状态：有文件只能 have；无文件不能 have；其余状态自由切换。"""
    edition = _get_edition_or_404(db, edition_id)
    target = (ebook_status or "").strip()
    if target not in EBOOK_STATUSES:
        raise AppError(
            422,
            "VALIDATION_ERROR",
            f"电子版状态不正确，可选值：{'、'.join(EBOOK_STATUSES)}",
            {"field": "ebook_status", "allowed": EBOOK_STATUSES},
        )

    file_count = _count_files(db, edition.id)
    if file_count > 0 and target != "have":
        raise conflict(
            "EBOOK_HAS_FILES",
            "该书目已有电子书文件，电子版状态只能为“已有”；如需调整状态请先删除文件",
            {"edition_id": edition.id, "ebook_status": edition.ebook_status, "file_count": file_count},
        )
    if file_count == 0 and target == "have":
        raise AppError(
            422,
            "EBOOK_FILE_REQUIRED",
            "该书目尚无电子书文件，不能设为“已有”，请先上传 PDF/EPUB",
            {"edition_id": edition.id, "field": "ebook_status"},
        )

    old_status = edition.ebook_status
    if old_status == target:
        return {"edition": edition_detail(db, edition)}

    edition.ebook_status = target
    edition.updated_at = utcnow()
    db.flush()
    record_audit(
        db,
        user.id,
        "ebook.status",
        "edition",
        edition.id,
        before={"ebook_status": old_status, "has_files": file_count > 0, "file_count": file_count},
        after={
            "edition_id": edition.id,
            "title": edition.title,
            "ebook_status": target,
            "previous_ebook_status": old_status,
            "has_files": file_count > 0,
            "file_count": file_count,
        },
        request_id=request_id,
    )
    db.commit()
    return {"edition": edition_detail(db, db.get(Edition, edition_id))}


# ---------------------------------------------------------------------------
# 电子书补全清单
# ---------------------------------------------------------------------------
def _parse_status_filter(status: str | None) -> set[str] | None:
    raw = (status or "").strip()
    if not raw or raw.lower() == "all":
        return None
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    if not parts or any(p.lower() == "all" for p in parts):
        return None
    invalid = sorted({p for p in parts if p not in EBOOK_STATUSES})
    if invalid:
        raise AppError(
            422,
            "VALIDATION_ERROR",
            f"电子版状态筛选值不正确：{'、'.join(invalid)}",
            {"field": "status", "allowed": EBOOK_STATUSES},
        )
    return set(parts)


def _completion_sort_key(item: dict) -> tuple:
    ts = item.get("updated_at")
    if ts is not None and ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    epoch = ts.timestamp() if ts is not None else 0.0
    return (
        0 if item.get("key_flag") else 1,
        _EBOOK_STATUS_ORDER.get(str(item.get("ebook_status") or ""), 99),
        -epoch,
        -int(item.get("edition_id") or 0),
    )


def list_completion(db: Session, status: str | None = None) -> dict:
    """电子书补全清单：全量状态计数 + 当前筛选列表（重点优先、wanted、missing 等）。"""
    statuses = _parse_status_filter(status)
    editions = list(
        db.scalars(
            select(Edition)
            .where(Edition.deleted_at.is_(None))
            .options(
                selectinload(Edition.copies),
                selectinload(Edition.ebooks),
                selectinload(Edition.contributor_links).selectinload(EditionContributor.contributor),
                selectinload(Edition.tag_links).selectinload(EditionTag.tag),
                selectinload(Edition.category).selectinload(Category.parent),
            )
        ).all()
    )

    user_ids = {e.uploaded_by for ed in editions for e in (ed.ebooks or []) if e.uploaded_by}
    names = _display_names(db, user_ids)
    counts: dict[str, int] = {key: 0 for key in EBOOK_STATUSES}
    items: list[dict] = []

    for ed in editions:
        if ed.ebook_status in counts:
            counts[ed.ebook_status] += 1
        if statuses is not None and ed.ebook_status not in statuses:
            continue
        info = book_list_item(ed)
        files = [ebook_dict(e, names.get(e.uploaded_by)) for e in sorted(ed.ebooks or [], key=lambda e: e.id)]
        items.append(
            {
                "edition_id": ed.id,
                "isbn13": ed.isbn13,
                "title": ed.title,
                "subtitle": ed.subtitle,
                "edition_statement": ed.edition_statement,
                "authors": info["authors"],
                "cover_url": info["cover_url"],
                "ebook_status": ed.ebook_status,
                "key_flag": ed.key_flag,
                "location": info["location"],
                "location_label": info["location_label"],
                "files": files,
                "updated_at": ed.updated_at,
            }
        )

    items.sort(key=_completion_sort_key)
    return {
        "counts": counts,
        "total": len(items),
        "total_all": len(editions),
        "items": items,
    }
