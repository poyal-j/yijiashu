"""备份：状态、手动执行与副本下载；恢复仅在部署端脚本执行（V1.0 补齐）。

- ``GET  /api/backup/status``：登录可见；返回计划、目录、上次备份、最近备份、上次恢复演练。
- ``POST /api/backup/run``：登录 + CSRF；同步执行一次手动备份并审计 ``backup.create``；
  ``BACKUP_ENABLED=false`` 时 409；已有备份在执行时 409 ``BACKUP_IN_PROGRESS``。
- ``GET  /api/backup/download/{filename}``：登录；严格文件名白名单 + 目录约束；attachment 下载；
  禁用 409；不存在/非法 404。
- 不提供任何网页恢复/覆盖入口（恢复由 ``scripts/restore_backup.py`` 在部署端执行）。
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Depends
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session

from ..config import Settings, get_settings
from ..db import get_db
from ..deps import get_current_user, get_request_id
from ..errors import AppError, conflict, not_found
from ..models import User
from ..services import backup as backup_service
from ..services.audit import record_audit

logger = logging.getLogger("yijiashu.backup.api")

router = APIRouter(tags=["backups"])


def _ensure_enabled(settings: Settings) -> None:
    if not bool(settings.backup_enabled):
        raise conflict("BACKUP_DISABLED", "备份功能未启用（BACKUP_ENABLED=false）")


@router.get("/backup/status")
def backup_status(
    user: User = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
):
    """备份状态：计划、目标目录、上次备份/最近备份、上次恢复演练、当前待备份内容概览。"""
    return backup_service.get_status(settings)


@router.post("/backup/run")
def run_backup(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    request_id: str = Depends(get_request_id),
    settings: Settings = Depends(get_settings),
):
    """立即执行一次手动备份并写入审计 ``backup.create``（不提供恢复）。"""
    _ensure_enabled(settings)
    try:
        summary = backup_service.create_backup(
            kind="manual",
            reason="api",
            actor_id=user.id,
            actor_name=user.display_name,
            settings=settings,
            lock_timeout=60.0,
        )
    except backup_service.BackupBusyError as exc:
        raise conflict("BACKUP_IN_PROGRESS", "已有备份任务正在执行，请稍后重试") from exc
    except backup_service.BackupError as exc:
        logger.warning("手动备份失败 actor=%s err=%s: %s", user.id, type(exc).__name__, exc)
        raise AppError(500, "BACKUP_FAILED", "备份失败，请稍后重试或查看服务日志") from exc
    except Exception as exc:  # noqa: BLE001 - 兜底：不把内部路径/堆栈返回前端
        logger.exception("手动备份异常 actor=%s", user.id)
        raise AppError(500, "BACKUP_FAILED", "备份失败，请稍后重试或查看服务日志") from exc

    contents = summary.get("contents") if isinstance(summary.get("contents"), dict) else {}
    after = {
        "filename": summary.get("filename"),
        "kind": summary.get("kind"),
        "reason": summary.get("reason"),
        "size_bytes": summary.get("size_bytes"),
        "db_sha256": contents.get("db_sha256"),
        "counts": contents.get("counts"),
        "covers": contents.get("covers"),
        "ebooks": contents.get("ebooks"),
        "removed": summary.get("removed") or [],
    }
    try:
        record_audit(
            db,
            user.id,
            "backup.create",
            "backup",
            None,
            after=after,
            request_id=request_id,
        )
        db.commit()
    except Exception:  # noqa: BLE001 - 备份已成功落盘；审计失败仅记录日志，避免误报备份失败
        logger.exception("备份审计写入失败 filename=%s actor=%s", summary.get("filename"), user.id)
        try:
            db.rollback()
        except Exception:
            pass
    return {"backup": summary, "message": "备份完成"}


@router.get("/backup/download/{filename}")
def download_backup(
    filename: str,
    user: User = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
):
    """下载备份副本：仅登录用户；仅白名单 ``backup-*.zip``；attachment 下载。"""
    _ensure_enabled(settings)
    path = backup_service.resolve_backup_download(filename, settings)
    if path is None:
        raise not_found("备份文件不存在")
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise not_found("备份文件不存在") from exc
    return FileResponse(
        path=str(path),
        media_type="application/zip",
        filename=path.name,
        headers={
            "Content-Length": str(size),
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )
