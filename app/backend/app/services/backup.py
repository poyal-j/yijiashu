"""每日备份与恢复演练（V1.0 补齐）。

设计要点：
- 数据库：使用 ``sqlite3.Connection.backup`` 生成一致性快照（不直接拷 WAL 文件），
  快照落盘后切回 ``journal_mode=DELETE`` 并做 ``integrity_check``，再打包；
- 内容：``database/library.sqlite3`` + ``covers/`` + ``ebooks/`` + ``manifest.json``；
- 写出：先写备份目录内临时 zip，``fsync`` 后 ``os.replace`` 原子落盘为
  ``backup-YYYYMMDD-HHMMSS.zip``（北京时间命名；同秒冲突追加 ``-2`` 等后缀）；
- 保留：按 ``BACKUP_KEEP_DAYS`` 清理旧 ``backup-*.zip``（绝不触碰目录内其他文件）；
- 历史：备份目录内 ``backup_manifest.json``（``runs``、``last_restore_drill``、``last_restore``），
  原子写 + 跨进程文件锁，避免并发覆盖；
- 恢复：网页端不提供覆盖入口；``scripts/restore_backup.py`` 在部署端执行。
  ``--drill`` 恢复到临时目录/空目录并校验 SQLite integrity_check、表计数、封面/电子书、
  数据库 sha256，成功后把演练记录写回原备份目录 manifest；真实恢复必须 ``--yes`` +
  ``--target``，默认拒绝覆盖非空目录，并自动保留 pre-restore 安全副本。

本模块不读取/不记录任何密钥；manifest 只包含备份元数据与文件哈希。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import stat
import tempfile
import threading
import time
import uuid
import zipfile
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Iterator

from ..config import Settings, get_settings
from ..constants import APP_VERSION

logger = logging.getLogger("yijiashu.backup")

# ---- 常量 -----------------------------------------------------------------
BACKUP_FORMAT = "yijiashu-backup"
BACKUP_FORMAT_VERSION = 1
HISTORY_FORMAT = "yijiashu-backup-manifest"
HISTORY_VERSION = 1
HISTORY_FILENAME = "backup_manifest.json"
LOCK_FILENAME = ".backup.lock"
DATABASE_ARCHIVE_PATH = "database/library.sqlite3"
DATABASE_FILENAME = "library.sqlite3"
BEIJING_TZ = timezone(timedelta(hours=8))
TIMEZONE_NAME = "Asia/Shanghai"
BACKUP_KINDS = ("auto", "manual")
DEFAULT_RECENT_LIMIT = 10
MAX_HISTORY_RUNS = 50
MAX_MANIFEST_BYTES = 16 * 1024 * 1024
HASH_CHUNK_SIZE = 1024 * 1024
STALE_TMP_SECONDS = 24 * 60 * 60

# 白名单：仅接受本模块生成的备份文件名（可带同秒冲突后缀 -2..-999）
BACKUP_FILENAME_RE = re.compile(r"^backup-(\d{8})-(\d{6})(?:-(\d{1,3}))?\.zip$")
TMP_FILE_RE = re.compile(r"^\.(?:backup-\d{8}-\d{6}(?:-\d{1,3})?\.zip|backup_manifest\.json)\.tmp-[0-9a-f]+$")


# ---- 异常 -----------------------------------------------------------------
class BackupError(Exception):
    """备份/恢复相关错误基类。"""


class BackupBusyError(BackupError):
    """已有备份/历史写入任务占用锁。"""


class BackupValidationError(BackupError):
    """备份包/恢复结果校验失败。"""


class BackupRefusedError(BackupError):
    """出于安全考虑拒绝执行（例如未显式 --yes 覆盖目标目录）。"""


# ---- 时间工具 -------------------------------------------------------------
def _as_utc(value: datetime | None) -> datetime:
    if value is None:
        return datetime.now(timezone.utc)
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _parse_dt(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return _as_utc(value)
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _iso_utc(value: datetime) -> str:
    return _as_utc(value).isoformat(timespec="seconds")


def _iso_local(value: datetime) -> str:
    return _as_utc(value).astimezone(BEIJING_TZ).isoformat(timespec="seconds")


def _dt_from_filename(filename: str | None) -> datetime | None:
    """从 ``backup-YYYYMMDD-HHMMSS[-n].zip`` 解析北京时间并转 UTC。"""
    match = BACKUP_FILENAME_RE.fullmatch(str(filename or ""))
    if match is None:
        return None
    try:
        local = datetime.strptime(f"{match.group(1)}-{match.group(2)}", "%Y%m%d-%H%M%S")
    except ValueError:
        return None
    return local.replace(tzinfo=BEIJING_TZ).astimezone(timezone.utc)


def _backup_dir(settings: Settings) -> Path:
    return Path(settings.backup_path).expanduser().resolve()


def scheduled_hour(settings: Settings) -> int:
    """自动备份小时（北京时间，0-23）；非法配置回退到 3 点。"""
    try:
        hour = int(settings.backup_hour)
    except (TypeError, ValueError):
        hour = 3
    return max(0, min(23, hour))


def keep_days(settings: Settings) -> int:
    """保留天数；<=0 表示不自动清理（保留全部）。"""
    try:
        days = int(settings.backup_keep_days)
    except (TypeError, ValueError):
        days = 14
    return max(0, days)


# ---- 通用 IO 工具 ---------------------------------------------------------
def _sha256_file(path: Path) -> str:
    hasher = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(HASH_CHUNK_SIZE)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest()


def _is_sha256(value: Any) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value.lower())


def _iter_media_files(root: Path) -> list[Path]:
    """列出封面/电子书目录内可打包的普通文件（跳过隐藏文件、临时文件、符号链接）。"""
    root = Path(root)
    if not root.is_dir():
        return []
    found: list[Path] = []
    try:
        candidates = list(root.rglob("*"))
    except OSError:
        return []
    for path in candidates:
        try:
            if path.is_symlink() or not path.is_file():
                continue
            rel = path.relative_to(root)
        except (OSError, ValueError):
            continue
        if any(part.startswith(".") for part in rel.parts):
            continue
        if rel.name.endswith(".tmp"):
            continue
        found.append(path)
    found.sort(key=lambda p: p.relative_to(root).as_posix())
    return found


def _media_summary(root: Path) -> dict:
    files = _iter_media_files(root)
    total = 0
    for path in files:
        try:
            total += path.stat().st_size
        except OSError:
            pass
    return {"count": len(files), "size_bytes": total}


def _collect_media_paths(root: Path, arc_prefix: str) -> list[tuple[Path, str]]:
    root = Path(root)
    out: list[tuple[Path, str]] = []
    for path in _iter_media_files(root):
        rel = path.relative_to(root).as_posix()
        arcname = f"{arc_prefix}/{rel}"
        # 复用恢复端的路径白名单，确保自己生成的包一定可被自己安全恢复
        _safe_member_path(arcname)
        out.append((path, arcname))
    return out


# ---- 进程内/跨进程锁 ------------------------------------------------------
_PROCESS_LOCKS: dict[str, threading.Lock] = {}
_PROCESS_LOCKS_GUARD = threading.Lock()


def _process_lock_for(path: Path) -> threading.Lock:
    key = str(path)
    if os.name == "nt":
        key = key.lower()
    with _PROCESS_LOCKS_GUARD:
        lock = _PROCESS_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _PROCESS_LOCKS[key] = lock
        return lock


@contextmanager
def _backup_lock(backup_dir: Path, *, timeout: float = 30.0, poll: float = 0.1) -> Iterator[None]:
    """备份目录级的进程内 + 跨进程互斥锁（Windows 用 msvcrt，POSIX 用 flock）。

    锁文件持久保留（不删除），进程崩溃时由操作系统自动释放，不会留下死锁。
    """
    bdir = Path(backup_dir)
    try:
        bdir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise BackupError(f"无法创建备份目录：{exc}") from exc
    deadline = time.monotonic() + max(0.0, float(timeout))
    plock = _process_lock_for(bdir.resolve())
    if not plock.acquire(timeout=max(0.0, deadline - time.monotonic())):
        raise BackupBusyError("已有备份任务正在执行，请稍后重试")
    fh = None
    try:
        lock_path = bdir / LOCK_FILENAME
        while True:
            try:
                fh = open(lock_path, "a+b")
                fh.seek(0, os.SEEK_END)
                if fh.tell() == 0:
                    fh.write(b"\0")
                    fh.flush()
                fh.seek(0)
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if fh is not None:
                    try:
                        fh.close()
                    except OSError:
                        pass
                    fh = None
                if time.monotonic() >= deadline:
                    raise BackupBusyError("已有备份任务正在执行，请稍后重试")
                time.sleep(poll)
        yield
    finally:
        if fh is not None:
            try:
                if os.name == "nt":
                    import msvcrt

                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                fh.close()
            except OSError:
                pass
        plock.release()


# ---- 原子 JSON 读写 -------------------------------------------------------
def _atomic_write_json(path: Path, payload: dict) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.tmp-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    data = json.dumps(payload, ensure_ascii=False, indent=2, default=str)
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(data)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        last_error: OSError | None = None
        for attempt in range(10):
            try:
                os.replace(tmp, path)
                return
            except PermissionError as exc:  # Windows 上读者短暂占用时重试
                last_error = exc
                time.sleep(0.05 * (attempt + 1))
        if last_error is not None:
            raise last_error
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def _read_history(backup_dir: Path) -> dict:
    default = {
        "format": HISTORY_FORMAT,
        "version": HISTORY_VERSION,
        "updated_at": None,
        "runs": [],
        "last_restore_drill": None,
    }
    path = Path(backup_dir) / HISTORY_FILENAME
    raw: str | None = None
    for attempt in range(5):
        try:
            raw = path.read_text(encoding="utf-8")
            break
        except FileNotFoundError:
            return default
        except OSError:
            time.sleep(0.05 * (attempt + 1))
        except UnicodeDecodeError:
            raw = None
            break
    if raw is None:
        if not path.exists():
            return default
        logger.warning("备份历史文件无法读取或编码异常，按空历史处理：%s", path)
        return default
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        logger.warning("备份历史文件 JSON 损坏，按空历史处理：%s", path)
        return default
    if not isinstance(data, dict):
        return default
    out = dict(data)
    out["format"] = HISTORY_FORMAT
    out["version"] = HISTORY_VERSION
    if not isinstance(out.get("runs"), list):
        out["runs"] = []
    if out.get("last_restore_drill") is not None and not isinstance(out.get("last_restore_drill"), dict):
        out["last_restore_drill"] = None
    out.setdefault("updated_at", None)
    return out


def _write_history(backup_dir: Path, history: dict) -> None:
    _atomic_write_json(Path(backup_dir) / HISTORY_FILENAME, history)


def _update_history(
    backup_dir: Path,
    mutator: Callable[[dict], dict],
    *,
    lock_already_held: bool = False,
    timeout: float = 30.0,
) -> dict:
    def run() -> dict:
        history = _read_history(backup_dir)
        updated = mutator(history) or history
        _write_history(backup_dir, updated)
        return updated

    if lock_already_held:
        return run()
    with _backup_lock(backup_dir, timeout=timeout):
        return run()


def load_history(settings: Settings | None = None, *, backup_dir: str | Path | None = None) -> dict:
    """读取备份目录的 ``backup_manifest.json``（不存在/损坏时返回空历史）。"""
    if backup_dir is not None:
        bdir = Path(backup_dir).expanduser().resolve()
    else:
        bdir = _backup_dir(settings or get_settings())
    return _read_history(bdir)


# ---- 数据库快照 / 计数 ----------------------------------------------------
def _table_counts(conn: sqlite3.Connection) -> dict[str, int]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
    ).fetchall()
    counts: dict[str, int] = {}
    for row in rows:
        name = str(row[0])
        quoted = '"' + name.replace('"', '""') + '"'
        counts[name] = int(conn.execute(f"SELECT COUNT(*) FROM {quoted}").fetchone()[0])
    return counts


def _snapshot_sqlite(source: Path, destination: Path) -> dict[str, int]:
    """用 SQLite backup API 生成一致性快照（包含 WAL 中已提交的数据），返回表计数。"""
    source = Path(source)
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        src = sqlite3.connect(str(source), timeout=30.0)
    except sqlite3.Error as exc:
        raise BackupError(f"无法打开数据库：{exc}") from exc
    try:
        try:
            src.execute("PRAGMA busy_timeout=30000")
            dst = sqlite3.connect(str(destination))
            try:
                src.backup(dst)
                # 快照切回单文件模式，避免恢复后依赖 -wal/-shm
                dst.execute("PRAGMA journal_mode=DELETE")
                dst.commit()
                row = dst.execute("PRAGMA integrity_check").fetchone()
                if not row or str(row[0]).lower() != "ok":
                    detail = str(row[0]) if row else "unknown"
                    raise BackupError(f"数据库快照完整性检查未通过：{detail}")
                return _table_counts(dst)
            finally:
                dst.close()
        except sqlite3.Error as exc:
            raise BackupError(f"数据库快照失败：{exc}") from exc
    finally:
        src.close()


# ---- 备份文件名 / 清理 ----------------------------------------------------
def _pick_filename(backup_dir: Path, now: datetime) -> str:
    local = _as_utc(now).astimezone(BEIJING_TZ)
    base = f"backup-{local:%Y%m%d-%H%M%S}"
    candidate = f"{base}.zip"
    if not (backup_dir / candidate).exists():
        return candidate
    for n in range(2, 1000):
        candidate = f"{base}-{n}.zip"
        if not (backup_dir / candidate).exists():
            return candidate
    raise BackupError("同一秒内备份次数过多，无法生成唯一文件名")


def _cleanup_stale_tmp(backup_dir: Path) -> None:
    """清理上次异常退出遗留的临时 zip/JSON（仅超过 24 小时的，避免误删正在写入的文件）。"""
    cutoff = time.time() - STALE_TMP_SECONDS
    try:
        entries = list(backup_dir.iterdir())
    except OSError:
        return
    for path in entries:
        try:
            if not path.is_file() or not TMP_FILE_RE.fullmatch(path.name):
                continue
            if path.stat().st_mtime < cutoff:
                path.unlink()
        except OSError:
            continue


def _cleanup_old_backups(backup_dir: Path, *, now: datetime, keep: int, keep_filename: str) -> list[str]:
    """按保留天数删除旧 ``backup-*.zip``；只处理白名单文件名，其他文件一律不动。"""
    if keep <= 0:
        return []
    cutoff = _as_utc(now) - timedelta(days=keep)
    removed: list[str] = []
    try:
        entries = sorted(backup_dir.iterdir(), key=lambda p: p.name)
    except OSError:
        return removed
    for path in entries:
        try:
            if not path.is_file() or path.name == keep_filename:
                continue
            if not BACKUP_FILENAME_RE.fullmatch(path.name):
                continue
            created = _dt_from_filename(path.name)
            if created is None or created >= cutoff:
                continue
            path.unlink()
            removed.append(path.name)
        except OSError as exc:
            logger.warning("清理旧备份失败 file=%s err=%s", path.name, type(exc).__name__)
    return removed


# ---- 恢复端安全校验 -------------------------------------------------------
def _safe_member_path(name: Any) -> PurePosixPath:
    """校验 zip 内文件路径：仅允许 database/library.sqlite3、covers/*、ebooks/*。"""
    if not isinstance(name, str) or not name.strip():
        raise BackupValidationError("备份包包含空路径")
    if "\\" in name or "\x00" in name or name.startswith("/") or ":" in name:
        raise BackupValidationError(f"备份包包含非法路径：{name!r}")
    pure = PurePosixPath(name)
    if pure.is_absolute() or any(part in {"", ".", ".."} for part in pure.parts):
        raise BackupValidationError(f"备份包包含非法路径：{name!r}")
    parts = pure.parts
    if parts[0] == "manifest.json":
        if len(parts) != 1:
            raise BackupValidationError(f"备份包包含非法路径：{name!r}")
    elif parts[0] == "database":
        if name != DATABASE_ARCHIVE_PATH:
            raise BackupValidationError(f"备份包包含不允许的数据库路径：{name!r}")
    elif parts[0] in {"covers", "ebooks"}:
        if len(parts) < 2:
            raise BackupValidationError(f"备份包包含非法路径：{name!r}")
    else:
        raise BackupValidationError(f"备份包包含不允许的条目：{name!r}")
    return pure


def _safe_dir_path(name: str) -> None:
    """校验 zip 内目录条目（可选，仅允许 database/、covers/、ebooks/ 下的目录）。"""
    trimmed = name[:-1]
    if not trimmed or "\\" in trimmed or "\x00" in trimmed or trimmed.startswith("/") or ":" in trimmed:
        raise BackupValidationError(f"备份包包含非法目录：{name!r}")
    pure = PurePosixPath(trimmed)
    if pure.is_absolute() or any(part in {"", ".", ".."} for part in pure.parts):
        raise BackupValidationError(f"备份包包含非法目录：{name!r}")
    if pure.parts[0] not in {"database", "covers", "ebooks"}:
        raise BackupValidationError(f"备份包包含不允许的目录：{name!r}")
    if pure.parts[0] == "database" and trimmed != "database":
        raise BackupValidationError(f"备份包包含不允许的目录：{name!r}")


def _validate_file_entry(raw: Any, where: str) -> dict:
    if not isinstance(raw, dict):
        raise BackupValidationError(f"manifest 中 {where} 含非法条目")
    path = raw.get("path")
    size = raw.get("size_bytes")
    sha = raw.get("sha256")
    pure = _safe_member_path(path)
    if pure.parts == ("manifest.json",):
        raise BackupValidationError(f"manifest 中 {where} 不允许包含 manifest.json 自身")
    if not isinstance(size, int) or isinstance(size, bool) or size < 0:
        raise BackupValidationError(f"manifest 中 {where} 的大小非法：{path!r}")
    if not _is_sha256(sha):
        raise BackupValidationError(f"manifest 中 {where} 的 sha256 非法：{path!r}")
    return {"path": pure.as_posix(), "size_bytes": int(size), "sha256": str(sha).lower()}


def _validate_manifest(manifest: Any) -> dict:
    """校验 zip 内 manifest.json 的结构与内部一致性（不信任备份包内容）。"""
    if not isinstance(manifest, dict):
        raise BackupValidationError("manifest.json 不是 JSON 对象")
    if manifest.get("format") != BACKUP_FORMAT:
        raise BackupValidationError("不支持的备份格式")
    format_version = manifest.get("format_version")
    if (
        not isinstance(format_version, int)
        or isinstance(format_version, bool)
        or format_version < 1
        or format_version > BACKUP_FORMAT_VERSION
    ):
        raise BackupValidationError("不支持的备份格式版本")
    if _parse_dt(manifest.get("created_at")) is None:
        raise BackupValidationError("manifest 缺少有效的 created_at")
    if manifest.get("kind") not in BACKUP_KINDS:
        raise BackupValidationError("manifest 缺少有效的 kind（auto/manual）")
    app_version = manifest.get("app_version")
    if not isinstance(app_version, str) or not app_version.strip():
        raise BackupValidationError("manifest 缺少 app_version")
    contents = manifest.get("contents")
    if not isinstance(contents, dict):
        raise BackupValidationError("manifest 缺少 contents")
    counts = contents.get("counts")
    if not isinstance(counts, dict):
        raise BackupValidationError("manifest.contents.counts 格式不正确")
    for key, value in counts.items():
        if not isinstance(key, str) or not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise BackupValidationError("manifest.contents.counts 含非法计数")
    db_sha = contents.get("db_sha256")
    if not _is_sha256(db_sha):
        raise BackupValidationError("manifest.contents.db_sha256 格式不正确")
    files = manifest.get("files")
    if not isinstance(files, list) or not files:
        raise BackupValidationError("manifest.files 缺失或为空")
    entries: dict[str, dict] = {}
    for raw in files:
        entry = _validate_file_entry(raw, "files")
        if entry["path"] in entries:
            raise BackupValidationError(f"manifest.files 存在重复路径：{entry['path']}")
        entries[entry["path"]] = entry
    db_entry = entries.get(DATABASE_ARCHIVE_PATH)
    if db_entry is None:
        raise BackupValidationError("备份包缺少数据库快照条目")
    if db_entry["sha256"] != str(db_sha).lower():
        raise BackupValidationError("manifest 中数据库 sha256 不一致")
    media_total = 0
    for section in ("covers", "ebooks"):
        sec = contents.get(section)
        if not isinstance(sec, dict):
            raise BackupValidationError(f"manifest.contents.{section} 格式不正确")
        count = sec.get("count")
        size = sec.get("size_bytes")
        sec_files = sec.get("files")
        if not isinstance(count, int) or isinstance(count, bool) or count < 0:
            raise BackupValidationError(f"manifest.contents.{section}.count 非法")
        if not isinstance(size, int) or isinstance(size, bool) or size < 0:
            raise BackupValidationError(f"manifest.contents.{section}.size_bytes 非法")
        if not isinstance(sec_files, list):
            raise BackupValidationError(f"manifest.contents.{section}.files 缺失")
        seen: set[str] = set()
        for raw in sec_files:
            entry = _validate_file_entry(raw, f"contents.{section}.files")
            if not entry["path"].startswith(section + "/"):
                raise BackupValidationError(f"manifest.contents.{section} 含错误路径：{entry['path']}")
            if entry["path"] in seen:
                raise BackupValidationError(f"manifest.contents.{section} 含重复路径：{entry['path']}")
            seen.add(entry["path"])
            full = entries.get(entry["path"])
            if full is None or full != entry:
                raise BackupValidationError(f"manifest.files 与 contents.{section} 不一致：{entry['path']}")
        subset = {p: e for p, e in entries.items() if p.startswith(section + "/")}
        if seen != set(subset):
            raise BackupValidationError(f"manifest.files 与 contents.{section} 文件集合不一致")
        if count != len(subset):
            raise BackupValidationError(f"manifest.contents.{section}.count 与实际文件数不一致")
        if size != sum(e["size_bytes"] for e in subset.values()):
            raise BackupValidationError(f"manifest.contents.{section}.size_bytes 与实际不一致")
        media_total += len(subset)
    if len(entries) != 1 + media_total:
        raise BackupValidationError("manifest.files 含未归属文件")
    return manifest


def _read_and_validate_zip(zf: zipfile.ZipFile) -> tuple[dict, bytes, dict[str, zipfile.ZipInfo]]:
    """校验 zip 条目路径/类型，读取并校验 manifest.json，核对 zip 条目集合与 manifest 一致。"""
    file_infos: dict[str, zipfile.ZipInfo] = {}
    for info in zf.infolist():
        name = info.filename
        if not isinstance(name, str) or not name:
            raise BackupValidationError("备份包包含空条目名")
        if info.flag_bits & 0x1:
            raise BackupValidationError(f"不支持加密的备份条目：{name!r}")
        if name.endswith("/"):
            _safe_dir_path(name)
            continue
        _safe_member_path(name)
        mode = info.external_attr >> 16
        if mode and stat.S_ISLNK(mode):
            raise BackupValidationError(f"备份包不允许符号链接：{name!r}")
        if name in file_infos:
            raise BackupValidationError(f"备份包存在重复条目：{name!r}")
        file_infos[name] = info
    minfo = file_infos.get("manifest.json")
    if minfo is None:
        raise BackupValidationError("备份包缺少 manifest.json")
    if minfo.file_size > MAX_MANIFEST_BYTES:
        raise BackupValidationError("manifest.json 过大")
    try:
        with zf.open(minfo) as fh:
            raw = fh.read(MAX_MANIFEST_BYTES + 1)
    except (zipfile.BadZipFile, OSError, RuntimeError) as exc:
        raise BackupValidationError(f"读取 manifest.json 失败：{exc}") from exc
    if len(raw) > MAX_MANIFEST_BYTES:
        raise BackupValidationError("manifest.json 过大")
    try:
        manifest = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BackupValidationError("manifest.json 不是有效的 JSON") from exc
    manifest = _validate_manifest(manifest)
    expected = {entry["path"] for entry in manifest["files"]} | {"manifest.json"}
    actual = set(file_infos)
    extra = sorted(actual - expected)
    missing = sorted(expected - actual)
    if extra:
        raise BackupValidationError(f"备份包含未声明的文件：{', '.join(extra[:3])}")
    if missing:
        raise BackupValidationError(f"备份包缺少 manifest 声明的文件：{', '.join(missing[:3])}")
    for entry in manifest["files"]:
        info = file_infos[entry["path"]]
        if info.file_size != entry["size_bytes"]:
            raise BackupValidationError(f"备份条目大小与 manifest 不一致：{entry['path']}")
    return manifest, raw, file_infos


def validate_backup_zip(zip_path: str | Path) -> dict:
    """轻量校验备份包（结构、条目路径、manifest、文件大小），不落盘/不逐个读文件哈希。"""
    path = Path(zip_path).expanduser()
    if not path.is_file():
        raise BackupValidationError("备份文件不存在")
    try:
        with zipfile.ZipFile(path, "r") as zf:
            manifest, _raw, file_infos = _read_and_validate_zip(zf)
    except zipfile.BadZipFile as exc:
        raise BackupValidationError(f"备份不是有效的 zip 文件：{exc}") from exc
    except OSError as exc:
        raise BackupValidationError(f"无法读取备份文件：{exc}") from exc
    return {
        "path": str(path),
        "zip_size_bytes": path.stat().st_size,
        "manifest": manifest,
        "files": manifest["files"],
        "member_count": len(file_infos),
    }


def extract_backup_zip(zip_path: str | Path, target_dir: str | Path, *, require_empty: bool = True) -> dict:
    """安全解压并逐文件校验大小/sha256（CRC 由 zipfile 读取时校验）。

    - 只解压 manifest 声明的白名单路径，拒绝目录穿越、符号链接、加密条目、额外文件；
    - ``require_empty=True`` 时拒绝覆盖非空目标目录；
    - 失败时可能留下部分文件，调用方负责清理（临时/暂存目录）。
    """
    path = Path(zip_path).expanduser()
    target = Path(target_dir).expanduser()
    if not path.is_file():
        raise BackupValidationError("备份文件不存在")
    if target.exists():
        if not target.is_dir():
            raise BackupError("恢复目标路径不是目录")
        if require_empty and any(target.iterdir()):
            raise BackupError("恢复目标目录非空，拒绝覆盖")
    else:
        target.mkdir(parents=True, exist_ok=True)
    target_resolved = target.resolve()
    try:
        with zipfile.ZipFile(path, "r") as zf:
            manifest, raw_manifest, file_infos = _read_and_validate_zip(zf)
            (target / "manifest.json").write_bytes(raw_manifest)
            verified = 0
            for entry in manifest["files"]:
                rel = entry["path"]
                pure = _safe_member_path(rel)
                dest = (target / Path(*pure.parts)).resolve()
                try:
                    dest.relative_to(target_resolved)
                except ValueError as exc:
                    raise BackupValidationError(f"非法恢复路径：{rel}") from exc
                dest.parent.mkdir(parents=True, exist_ok=True)
                hasher = hashlib.sha256()
                total = 0
                try:
                    with zf.open(file_infos[rel]) as src, open(dest, "wb") as out:
                        while True:
                            chunk = src.read(HASH_CHUNK_SIZE)
                            if not chunk:
                                break
                            out.write(chunk)
                            hasher.update(chunk)
                            total += len(chunk)
                except zipfile.BadZipFile as exc:
                    raise BackupValidationError(f"备份条目损坏：{rel}") from exc
                if total != entry["size_bytes"]:
                    raise BackupValidationError(f"恢复文件大小不一致：{rel}")
                if hasher.hexdigest() != entry["sha256"]:
                    raise BackupValidationError(f"恢复文件 sha256 不一致：{rel}")
                verified += 1
    except zipfile.BadZipFile as exc:
        raise BackupValidationError(f"备份不是有效的 zip 文件：{exc}") from exc
    for sub in ("covers", "ebooks"):
        (target / sub).mkdir(parents=True, exist_ok=True)
    db_path = target / Path(*PurePosixPath(DATABASE_ARCHIVE_PATH).parts)
    if not db_path.is_file():
        raise BackupValidationError("恢复后缺少数据库文件")
    return {
        "manifest": manifest,
        "target": str(target),
        "database_path": str(db_path),
        "covers_dir": str(target / "covers"),
        "ebooks_dir": str(target / "ebooks"),
        "manifest_path": str(target / "manifest.json"),
        "files_verified": verified,
    }


def _verify_media_dir(target: Path, root_name: str, expected_files: list[dict]) -> dict:
    root = target / root_name
    actual_map: dict[str, Path] = {}
    if root.is_dir():
        for path in sorted(root.rglob("*")):
            try:
                if path.is_symlink() or not path.is_file():
                    continue
                rel = path.relative_to(root).as_posix()
            except (OSError, ValueError):
                continue
            actual_map[f"{root_name}/{rel}"] = path
    expected_map = {entry["path"]: entry for entry in expected_files}
    missing = sorted(set(expected_map) - set(actual_map))
    extra = sorted(set(actual_map) - set(expected_map))
    size_mismatch: list[str] = []
    sha_mismatch: list[str] = []
    for rel, expected in expected_map.items():
        path = actual_map.get(rel)
        if path is None:
            continue
        try:
            if path.stat().st_size != expected["size_bytes"]:
                size_mismatch.append(rel)
                continue
            if _sha256_file(path) != expected["sha256"]:
                sha_mismatch.append(rel)
        except OSError:
            size_mismatch.append(rel)
    ok = not missing and not extra and not size_mismatch and not sha_mismatch
    return {
        "expected": len(expected_map),
        "actual": len(actual_map),
        "match": ok,
        "missing": missing,
        "extra": extra,
        "size_mismatch": size_mismatch,
        "sha_mismatch": sha_mismatch,
    }


def _verify_restored(extracted: dict) -> dict:
    """对已解压的备份做完整性校验：SQLite integrity_check、表计数、封面/电子书、数据库哈希。"""
    manifest = extracted["manifest"]
    target = Path(extracted["target"])
    db_path = Path(extracted["database_path"])
    expected_db_sha = manifest["contents"]["db_sha256"]
    expected_counts = manifest["contents"]["counts"]
    try:
        db_sha = _sha256_file(db_path)
    except OSError:
        db_sha = ""
    db_sha_match = db_sha == expected_db_sha
    actual_counts: dict[str, int] = {}
    try:
        conn = sqlite3.connect(str(db_path))
        try:
            rows = conn.execute("PRAGMA integrity_check").fetchall()
            integrity = "ok" if rows == [("ok",)] else "; ".join(str(row[0]) for row in rows[:5]) or "unknown"
            actual_counts = _table_counts(conn)
        finally:
            conn.close()
    except sqlite3.Error as exc:
        integrity = f"error: {exc}"
    counts_match = actual_counts == expected_counts
    covers = _verify_media_dir(target, "covers", manifest["contents"]["covers"]["files"])
    ebooks = _verify_media_dir(target, "ebooks", manifest["contents"]["ebooks"]["files"])
    integrity_ok = integrity == "ok"
    ok = integrity_ok and counts_match and covers["match"] and ebooks["match"] and db_sha_match
    return {
        "integrity_check": integrity,
        "integrity_ok": integrity_ok,
        "counts_expected": expected_counts,
        "counts_actual": actual_counts,
        "counts_match": counts_match,
        "covers": covers,
        "ebooks": ebooks,
        "db_sha256_match": db_sha_match,
        "ok": ok,
    }


def _verification_error(verification: dict) -> str:
    parts: list[str] = []
    if not verification.get("integrity_ok"):
        parts.append(f"SQLite integrity_check 未通过（{verification.get('integrity_check')}）")
    if not verification.get("counts_match"):
        expected = verification.get("counts_expected") or {}
        actual = verification.get("counts_actual") or {}
        diff = [
            f"{key}: 期望 {expected.get(key)} 实际 {actual.get(key)}"
            for key in sorted(set(expected) | set(actual))
            if expected.get(key) != actual.get(key)
        ]
        parts.append("表计数不一致（" + "，".join(diff[:6]) + "）")
    for key, label in (("covers", "封面"), ("ebooks", "电子书")):
        info = verification.get(key) or {}
        if not info.get("match"):
            bits: list[str] = []
            if info.get("missing"):
                bits.append(f"缺少 {len(info['missing'])} 个")
            if info.get("extra"):
                bits.append(f"多出 {len(info['extra'])} 个")
            if info.get("size_mismatch"):
                bits.append(f"大小不一致 {len(info['size_mismatch'])} 个")
            if info.get("sha_mismatch"):
                bits.append(f"哈希不一致 {len(info['sha_mismatch'])} 个")
            parts.append(
                f"{label}核对失败（{'，'.join(bits) or '数量不一致'}；期望 {info.get('expected', 0)} 实际 {info.get('actual', 0)}）"
            )
    if not verification.get("db_sha256_match"):
        parts.append("数据库 sha256 与 manifest 不一致")
    return "；".join(parts) or "恢复校验未通过"


# ---- 历史运行记录 ---------------------------------------------------------
def _compact_contents(contents: Any) -> dict:
    data = contents if isinstance(contents, dict) else {}
    out: dict[str, Any] = {
        "database": DATABASE_ARCHIVE_PATH,
        "db_sha256": data.get("db_sha256"),
        "counts": dict(data.get("counts") or {}) if isinstance(data.get("counts"), dict) else {},
    }
    for section in ("covers", "ebooks"):
        sec = data.get(section) if isinstance(data.get(section), dict) else {}
        out[section] = {
            "count": int(sec.get("count") or 0),
            "size_bytes": int(sec.get("size_bytes") or 0),
        }
    return out


def _manifest_run(manifest: dict, *, size_bytes: int) -> dict:
    contents = manifest["contents"]
    return {
        "filename": manifest["filename"],
        "created_at": manifest["created_at"],
        "created_at_local": manifest.get("created_at_local"),
        "size_bytes": int(size_bytes),
        "kind": manifest["kind"],
        "reason": manifest.get("reason"),
        "actor_id": manifest.get("actor_id"),
        "actor_name": manifest.get("actor_name"),
        "app_version": manifest.get("app_version"),
        "files_count": len(manifest["files"]),
        "contents": _compact_contents(contents),
    }


def _run_sort_key(run: dict) -> tuple[datetime, str]:
    created = _parse_dt(run.get("created_at")) or _dt_from_filename(run.get("filename"))
    if created is None:
        created = datetime(1970, 1, 1, tzinfo=timezone.utc)
    return created, str(run.get("filename") or "")


def _normalize_run(raw: dict, filename: str, backup_dir: Path) -> dict:
    run = dict(raw)
    run["filename"] = filename
    run["contents"] = _compact_contents(run.get("contents"))
    created = _parse_dt(run.get("created_at")) or _dt_from_filename(filename)
    if created is not None:
        run["created_at"] = _iso_utc(created)
        if not run.get("created_at_local"):
            run["created_at_local"] = _iso_local(created)
    if not run.get("size_bytes"):
        try:
            run["size_bytes"] = (backup_dir / filename).stat().st_size
        except OSError:
            run["size_bytes"] = 0
    run.setdefault("kind", "manual")
    run.setdefault("reason", None)
    run.setdefault("actor_id", None)
    run.setdefault("actor_name", None)
    run.setdefault("app_version", None)
    run.setdefault("files_count", None)
    return run


def _run_from_zip(zip_path: Path) -> dict | None:
    """从备份 zip 内的 manifest.json 重建一条 run 摘要（历史缺失时的兜底）。"""
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            manifest, _raw, _infos = _read_and_validate_zip(zf)
        run = _manifest_run(manifest, size_bytes=zip_path.stat().st_size)
        run["filename"] = zip_path.name
        return _normalize_run(run, zip_path.name, zip_path.parent)
    except (BackupError, zipfile.BadZipFile, OSError, ValueError) as exc:
        logger.warning("读取备份包信息失败 file=%s err=%s", zip_path.name, type(exc).__name__)
        return None


def _existing_runs(backup_dir: Path, history: dict | None = None, *, scan_extra_zips: bool = True) -> list[dict]:
    """返回备份目录中实际存在的备份 run（manifest 历史 + 未登记 zip 的兜底扫描），最新在前。"""
    bdir = Path(backup_dir)
    history = history if history is not None else _read_history(bdir)
    runs: list[dict] = []
    seen: set[str] = set()
    for raw in history.get("runs") or []:
        if not isinstance(raw, dict):
            continue
        filename = raw.get("filename")
        if not isinstance(filename, str) or not BACKUP_FILENAME_RE.fullmatch(filename) or filename in seen:
            continue
        try:
            exists = (bdir / filename).is_file()
        except OSError:
            exists = False
        if not exists:
            continue
        runs.append(_normalize_run(raw, filename, bdir))
        seen.add(filename)
    if scan_extra_zips and bdir.is_dir():
        try:
            names = sorted((p.name for p in bdir.iterdir()), reverse=True)
        except OSError:
            names = []
        for name in names:
            if name in seen or not BACKUP_FILENAME_RE.fullmatch(name):
                continue
            path = bdir / name
            try:
                if not path.is_file():
                    continue
            except OSError:
                continue
            entry = _run_from_zip(path)
            if entry is not None:
                runs.append(entry)
                seen.add(name)
    runs.sort(key=_run_sort_key, reverse=True)
    return runs


def _public_run(run: dict, backup_dir: Path) -> dict:
    filename = run.get("filename")
    contents = _compact_contents(run.get("contents"))
    out: dict[str, Any] = {
        "filename": filename,
        "created_at": run.get("created_at"),
        "created_at_local": run.get("created_at_local"),
        "size_bytes": int(run.get("size_bytes") or 0),
        "kind": run.get("kind"),
        "reason": run.get("reason"),
        "actor_id": run.get("actor_id"),
        "actor_name": run.get("actor_name"),
        "app_version": run.get("app_version"),
        "files_count": run.get("files_count"),
        "contents": contents,
        "exists": False,
    }
    if isinstance(filename, str) and BACKUP_FILENAME_RE.fullmatch(filename):
        path = Path(backup_dir) / filename
        try:
            out["exists"] = path.is_file()
            if out["exists"] and not out["size_bytes"]:
                out["size_bytes"] = path.stat().st_size
        except OSError:
            out["exists"] = False
        out["download_url"] = f"/api/backup/download/{filename}"
    return out


# ---- 打包 -----------------------------------------------------------------
def _zip_info(arcname: str, compress_type: int) -> zipfile.ZipInfo:
    info = zipfile.ZipInfo(filename=arcname, date_time=time.localtime(time.time())[:6])
    info.compress_type = compress_type
    info.external_attr = 0o600 << 16
    return info


def _zip_add_file(zf: zipfile.ZipFile, source: Path, arcname: str, *, compress_type: int) -> dict:
    """把源文件流式写入 zip 并同步计算 sha256（一次读盘，避免“先哈希后打包”期间文件变化）。"""
    hasher = hashlib.sha256()
    size = 0
    info = _zip_info(arcname, compress_type)
    with open(source, "rb") as fh, zf.open(info, "w", force_zip64=True) as dst:
        while True:
            chunk = fh.read(HASH_CHUNK_SIZE)
            if not chunk:
                break
            dst.write(chunk)
            hasher.update(chunk)
            size += len(chunk)
    return {"path": arcname, "size_bytes": size, "sha256": hasher.hexdigest()}


def _zip_add_bytes(zf: zipfile.ZipFile, arcname: str, data: bytes, *, compress_type: int) -> None:
    info = _zip_info(arcname, compress_type)
    info.file_size = len(data)
    zf.writestr(info, data)


def _fsync_file(path: Path) -> None:
    try:
        with open(path, "r+b") as fh:
            fh.flush()
            os.fsync(fh.fileno())
    except OSError:
        pass


# ---- 创建备份 -------------------------------------------------------------
def create_backup(
    *,
    kind: str = "manual",
    reason: str | None = None,
    actor_id: int | None = None,
    actor_name: str | None = None,
    settings: Settings | None = None,
    now: datetime | None = None,
    lock_timeout: float = 60.0,
) -> dict:
    """执行一次完整备份，返回备份摘要（含 ``filename``、``contents``、``download_url`` 等）。

    - ``kind``：``manual``（手动/API/CLI）或 ``auto``（worker 每日自动）；
    - ``now``：可注入的当前时刻（UTC；测试与自动备份判定用）；
    - 备份目录优先 ``BACKUP_DIR``，否则 ``data/backups``；原子写入 zip；
    - 按保留天数清理旧 ``backup-*.zip`` 并更新 ``backup_manifest.json``。
    """
    settings = settings or get_settings()
    kind_norm = str(kind or "manual").strip().lower()
    if kind_norm not in BACKUP_KINDS:
        raise BackupError(f"不支持的备份类型：{kind!r}")
    now_utc = _as_utc(now)
    if reason is None:
        reason = "scheduled" if kind_norm == "auto" else "manual"
    if actor_name is None:
        actor_name = "系统" if kind_norm == "auto" else "命令行"
    actor_name_norm = str(actor_name).strip()[:120] or ("系统" if kind_norm == "auto" else "命令行")
    actor_id_norm = int(actor_id) if actor_id is not None else None

    db_path = Path(settings.db_path)
    if not db_path.is_file():
        raise BackupError(f"数据库文件不存在，无法备份：{db_path}")

    bdir = _backup_dir(settings)
    try:
        bdir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise BackupError(f"无法创建备份目录：{exc}") from exc
    with _backup_lock(bdir, timeout=lock_timeout):
        _cleanup_stale_tmp(bdir)
        filename = _pick_filename(bdir, now_utc)
        final_zip = bdir / filename
        tmp_zip: Path | None = None
        try:
            with tempfile.TemporaryDirectory(prefix="yijiashu-backup-") as tmpdir:
                snap_db = Path(tmpdir) / "database" / DATABASE_FILENAME
                counts = _snapshot_sqlite(db_path, snap_db)
                covers = _collect_media_paths(Path(settings.covers_path), "covers")
                ebooks = _collect_media_paths(Path(settings.ebooks_path), "ebooks")

                def build_manifest(db_entry: dict, cover_entries: list[dict], ebook_entries: list[dict]) -> dict:
                    files = [db_entry, *cover_entries, *ebook_entries]
                    return {
                        "format": BACKUP_FORMAT,
                        "format_version": BACKUP_FORMAT_VERSION,
                        "app_version": APP_VERSION,
                        "created_at": _iso_utc(now_utc),
                        "created_at_local": _iso_local(now_utc),
                        "timezone": TIMEZONE_NAME,
                        "kind": kind_norm,
                        "reason": reason,
                        "actor_id": actor_id_norm,
                        "actor_name": actor_name_norm,
                        "filename": filename,
                        "contents": {
                            "database": DATABASE_ARCHIVE_PATH,
                            "db_sha256": db_entry["sha256"],
                            "counts": counts,
                            "covers": {
                                "count": len(cover_entries),
                                "size_bytes": sum(e["size_bytes"] for e in cover_entries),
                                "files": cover_entries,
                            },
                            "ebooks": {
                                "count": len(ebook_entries),
                                "size_bytes": sum(e["size_bytes"] for e in ebook_entries),
                                "files": ebook_entries,
                            },
                        },
                        "files": files,
                    }

                tmp_zip = bdir / f".{filename}.tmp-{os.getpid()}-{uuid.uuid4().hex[:8]}"
                manifest = _write_backup_zip(
                    tmp_zip,
                    snap_db,
                    covers,
                    ebooks,
                    build_manifest=build_manifest,
                )
                _fsync_file(tmp_zip)
                os.replace(tmp_zip, final_zip)
                tmp_zip = None

            removed = _cleanup_old_backups(
                bdir,
                now=now_utc,
                keep=keep_days(settings),
                keep_filename=filename,
            )
            run = _manifest_run(manifest, size_bytes=final_zip.stat().st_size)

            def mutate(history: dict) -> dict:
                removed_set = set(removed)
                runs = [
                    item
                    for item in (history.get("runs") or [])
                    if isinstance(item, dict)
                    and item.get("filename") not in removed_set
                    and item.get("filename") != filename
                ]
                runs.append(run)
                runs.sort(key=_run_sort_key, reverse=True)
                history["runs"] = runs[:MAX_HISTORY_RUNS]
                history["format"] = HISTORY_FORMAT
                history["version"] = HISTORY_VERSION
                history["updated_at"] = _iso_utc(now_utc)
                history.setdefault("last_restore_drill", None)
                return history

            _update_history(bdir, mutate, lock_already_held=True)
            summary = _public_run(run, bdir)
            summary["removed"] = removed
            summary["backup_dir"] = str(bdir)
            logger.info(
                "backup created filename=%s kind=%s actor=%s size_bytes=%s tables=%s covers=%s ebooks=%s removed=%s",
                filename,
                kind_norm,
                actor_name_norm,
                summary["size_bytes"],
                len(counts),
                len(covers),
                len(ebooks),
                len(removed),
            )
            return summary
        except Exception:
            if tmp_zip is not None:
                try:
                    tmp_zip.unlink()
                except OSError:
                    pass
            raise


def _write_backup_zip(
    tmp_zip: Path,
    snap_db: Path,
    covers: list[tuple[Path, str]],
    ebooks: list[tuple[Path, str]],
    *,
    build_manifest: Callable[[dict, list[dict], list[dict]], dict],
) -> dict:
    """写 zip：数据库（deflate）+ 封面/电子书（store）+ manifest.json（deflate，最后写入）。"""
    with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED, allowZip64=True) as zf:
        db_entry = _zip_add_file(zf, snap_db, DATABASE_ARCHIVE_PATH, compress_type=zipfile.ZIP_DEFLATED)
        cover_entries = [
            _zip_add_file(zf, src, arcname, compress_type=zipfile.ZIP_STORED) for src, arcname in covers
        ]
        ebook_entries = [
            _zip_add_file(zf, src, arcname, compress_type=zipfile.ZIP_STORED) for src, arcname in ebooks
        ]
        manifest = build_manifest(db_entry, cover_entries, ebook_entries)
        raw = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")
        _zip_add_bytes(zf, "manifest.json", raw, compress_type=zipfile.ZIP_DEFLATED)
    return manifest


# ---- 状态查询 -------------------------------------------------------------
def _next_run_at(settings: Settings, now: datetime | None = None) -> str | None:
    if not bool(settings.backup_enabled):
        return None
    hour = scheduled_hour(settings)
    now_bj = _as_utc(now).astimezone(BEIJING_TZ)
    target = now_bj.replace(hour=hour, minute=0, second=0, microsecond=0)
    if now_bj >= target:
        target = target + timedelta(days=1)
    return _iso_utc(target)


def get_status(
    settings: Settings | None = None,
    *,
    recent_limit: int = DEFAULT_RECENT_LIMIT,
    now: datetime | None = None,
) -> dict:
    """读取备份状态（供 ``GET /api/backup/status`` 与 worker 判定使用）。"""
    settings = settings or get_settings()
    bdir = _backup_dir(settings)
    history = _read_history(bdir)
    runs = _existing_runs(bdir, history)
    limit = max(1, int(recent_limit))
    last_restore_drill = history.get("last_restore_drill")
    if not isinstance(last_restore_drill, dict):
        last_restore_drill = None
    hour = scheduled_hour(settings)
    keep = keep_days(settings)
    enabled = bool(settings.backup_enabled)
    return {
        "enabled": enabled,
        "schedule": {
            "hour": hour,
            "keep_days": keep,
            "timezone": TIMEZONE_NAME,
            "enabled": enabled,
            "label": f"每日 {hour:02d}:00（北京时间）",
            "next_run_at": _next_run_at(settings, now),
        },
        "backup_dir": str(bdir),
        "backup_dir_exists": bdir.is_dir(),
        "last_backup": _public_run(runs[0], bdir) if runs else None,
        "last_restore_drill": last_restore_drill,
        "recent": [_public_run(run, bdir) for run in runs[:limit]],
        # 当前待备份内容概览（与单个备份的 contents 结构相近；actual 以 last_backup 为准）
        "contents": {
            "includes": ["database", "covers", "ebooks", "manifest.json"],
            "database": DATABASE_ARCHIVE_PATH,
            "covers": _media_summary(Path(settings.covers_path)),
            "ebooks": _media_summary(Path(settings.ebooks_path)),
        },
        "server_time": _iso_utc(now or datetime.now(timezone.utc)),
    }


def has_backup_for_local_date(
    day: date,
    settings: Settings | None = None,
    *,
    backup_dir: str | Path | None = None,
) -> bool:
    """北京时间某日是否已有成功落盘（zip 存在）的备份（自动/手动均计）。"""
    settings = settings or get_settings()
    bdir = Path(backup_dir).expanduser().resolve() if backup_dir is not None else _backup_dir(settings)
    for run in _existing_runs(bdir):
        created = _parse_dt(run.get("created_at")) or _dt_from_filename(run.get("filename"))
        if created is not None and created.astimezone(BEIJING_TZ).date() == day:
            return True
    return False


def resolve_backup_download(filename: str, settings: Settings | None = None) -> Path | None:
    """下载白名单/路径校验：仅允许备份目录下的 ``backup-*.zip``，防目录穿越。"""
    settings = settings or get_settings()
    if not isinstance(filename, str) or not BACKUP_FILENAME_RE.fullmatch(filename):
        return None
    bdir = _backup_dir(settings)
    raw = bdir / filename
    try:
        if raw.is_symlink() or not raw.is_file():
            return None
        resolved = raw.resolve()
        resolved.relative_to(bdir)
    except (OSError, ValueError):
        return None
    return resolved


# ---- 演练记录写回 ---------------------------------------------------------
def record_restore_drill(
    record: dict,
    *,
    backup_dir: str | Path | None = None,
    settings: Settings | None = None,
    field: str = "last_restore_drill",
) -> dict:
    """把演练/恢复记录原子写回备份目录的 ``backup_manifest.json``（保留 runs 与其他字段）。"""
    settings = settings or get_settings()
    bdir = Path(backup_dir).expanduser().resolve() if backup_dir is not None else _backup_dir(settings)
    payload = {k: v for k, v in record.items() if k not in {"recorded", "record_error"}}

    def mutate(history: dict) -> dict:
        history[field] = payload
        history["updated_at"] = _iso_utc(datetime.now(timezone.utc))
        return history

    return _update_history(bdir, mutate, timeout=60.0)


# ---- 恢复演练 -------------------------------------------------------------
def _cleanup_restore_dir(target: Path) -> None:
    for name in ("manifest.json", "database", "covers", "ebooks"):
        path = target / name
        try:
            if path.is_symlink() or path.is_file():
                path.unlink()
            elif path.is_dir():
                shutil.rmtree(path, ignore_errors=True)
        except OSError:
            pass


def run_restore_drill(
    backup_path: str | Path,
    target_dir: str | Path | None = None,
    *,
    settings: Settings | None = None,
    record: bool = True,
) -> dict:
    """恢复演练（非破坏性）：解压到临时/空目录，校验完整性，写回 ``last_restore_drill``。

    - 不传 ``target_dir``：在系统临时目录演练，结束后自动清理；
    - 传 ``target_dir``：必须是空目录（或不存在），成功后保留以便人工查看；
    - 无论成功失败，都会把演练记录写回 *原备份所在目录* 的 ``backup_manifest.json``；
    - 不修改当前 ``data/`` 或任何业务数据库。
    """
    settings = settings or get_settings()
    backup = Path(backup_path).expanduser()
    started = time.monotonic()
    now = datetime.now(timezone.utc)
    auto_temp = target_dir is None
    target: Path | None = None
    target_created = False
    target_preexisted = False
    record_data: dict[str, Any] = {
        "mode": "drill",
        "at": _iso_utc(now),
        "at_local": _iso_local(now),
        "ok": False,
        "backup_filename": backup.name,
        "backup_path": str(backup),
        "error": None,
    }
    try:
        if not backup.is_file():
            raise BackupValidationError("备份文件不存在")
        if target_dir is not None:
            target = Path(target_dir).expanduser()
            if target.exists():
                if not target.is_dir():
                    raise BackupRefusedError("演练目标路径不是目录")
                if any(target.iterdir()):
                    raise BackupRefusedError("演练目标目录非空；请指定空目录，或留空以使用系统临时目录")
                target_preexisted = True
            else:
                target_created = True
        else:
            target = Path(tempfile.mkdtemp(prefix="yijiashu-restore-drill-"))
            target_created = True
        extracted = extract_backup_zip(backup, target, require_empty=True)
        manifest = extracted["manifest"]
        verification = _verify_restored(extracted)
        record_data.update(
            {
                "backup_created_at": manifest.get("created_at"),
                "backup_kind": manifest.get("kind"),
                "backup_app_version": manifest.get("app_version"),
                "files_verified": extracted["files_verified"],
                **verification,
            }
        )
        record_data["ok"] = bool(verification["ok"])
        if not verification["ok"]:
            record_data["error"] = _verification_error(verification)
    except Exception as exc:  # noqa: BLE001 - 演练记录需覆盖所有失败形态
        record_data["ok"] = False
        record_data["error"] = str(exc) or type(exc).__name__
    finally:
        # 仅清理“本次确实创建/使用了”的目录：
        # - auto_temp：系统临时目录，无论成败都删除；
        # - target_created：显式但原先不存在的目录，成功保留、失败删除；
        # - target_preexisted：已存在的空目录，成功保留、失败仅清理本次解压出的条目；
        # - 其余（非空目标被拒绝、目标为文件）：完全没有触碰目标目录，绝不能做任何清理。
        if target is not None:
            if auto_temp:
                shutil.rmtree(target, ignore_errors=True)
                record_data["target_removed"] = True
            elif target_created:
                if record_data.get("ok"):
                    record_data["target"] = str(target)
                    record_data["target_kept"] = True
                else:
                    shutil.rmtree(target, ignore_errors=True)
                    record_data["target_removed"] = True
            elif target_preexisted:
                if record_data.get("ok"):
                    record_data["target"] = str(target)
                    record_data["target_kept"] = True
                else:
                    _cleanup_restore_dir(target)
                    record_data["target_removed"] = True
    record_data["duration_ms"] = int((time.monotonic() - started) * 1000)
    covers_actual = int((record_data.get("covers") or {}).get("actual") or 0)
    ebooks_actual = int((record_data.get("ebooks") or {}).get("actual") or 0)
    if record_data["ok"]:
        table_count = len(record_data.get("counts_actual") or record_data.get("counts_expected") or {})
        record_data["message"] = (
            f"恢复演练通过：SQLite integrity_check=ok，表计数一致（{table_count} 张表），"
            f"封面 {covers_actual} 个、电子书 {ebooks_actual} 个"
        )
    else:
        record_data["message"] = f"恢复演练失败：{record_data.get('error') or '校验未通过'}"
    if record:
        try:
            if not backup.is_file():
                raise BackupError("备份文件不存在，无法写回演练记录")
            record_restore_drill(record_data, backup_dir=backup.parent, settings=settings)
            record_data["recorded"] = True
        except Exception as exc:  # noqa: BLE001 - 写回失败不淹没演练结论
            record_data["recorded"] = False
            record_data["record_error"] = f"{type(exc).__name__}: {exc}"
            logger.warning("写回恢复演练记录失败 backup_dir=%s err=%s", backup.parent, type(exc).__name__)
    return record_data


# ---- 真实恢复 -------------------------------------------------------------
def _unique_path(path: Path) -> Path:
    if not path.exists():
        return path
    for n in range(2, 1000):
        candidate = path.with_name(f"{path.name}-{n}")
        if not candidate.exists():
            return candidate
    raise BackupError(f"无法生成唯一路径：{path}")


def _move_path(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.replace(source, destination)
    except OSError:
        shutil.move(str(source), str(destination))


def _rollback_restore(
    target: Path,
    safety_dir: Path,
    *,
    moved_old: list[tuple[Path, Path]],
    applied_dirs: list[str],
    db_replaced: bool,
    safety_had_db: bool,
) -> None:
    """真实恢复中途失败时尽力回滚到恢复前状态（安全副本保留，便于人工兜底）。

    只删除“本次已移入目标”的新目录（``applied_dirs``）并把已移入安全副本的旧目录放回；
    对于尚未动过的目标目录内容不做任何删除，避免二次破坏。
    """
    try:
        for name in applied_dirs:
            current = target / name
            if current.is_symlink() or current.is_file():
                current.unlink()
            elif current.is_dir():
                shutil.rmtree(current, ignore_errors=True)
        for old, saved in moved_old:
            if saved.exists() and not old.exists():
                _move_path(saved, old)
        if db_replaced:
            for suffix in ("-wal", "-shm", "-journal"):
                stale = target / f"{DATABASE_FILENAME}{suffix}"
                if stale.is_file():
                    stale.unlink()
            if safety_had_db and (safety_dir / DATABASE_FILENAME).is_file():
                shutil.copy2(safety_dir / DATABASE_FILENAME, target / DATABASE_FILENAME)
                for suffix in ("-wal", "-shm"):
                    saved_sidecar = safety_dir / f"{DATABASE_FILENAME}{suffix}"
                    if saved_sidecar.is_file():
                        shutil.copy2(saved_sidecar, target / f"{DATABASE_FILENAME}{suffix}")
            else:
                restored_db = target / DATABASE_FILENAME
                if restored_db.is_file():
                    restored_db.unlink()
        logger.warning("真实恢复失败，已尽力回滚；安全副本保留于 %s", safety_dir)
    except Exception as exc:  # noqa: BLE001
        logger.warning("真实恢复失败且自动回滚未完成，请手动使用安全副本 %s（err=%s）", safety_dir, type(exc).__name__)


def restore_backup(
    backup_path: str | Path,
    target_dir: str | Path | None,
    *,
    yes: bool = False,
    settings: Settings | None = None,
    record: bool = True,
) -> dict:
    """真实恢复（部署端脚本调用；不会由网页 API 触发）。

    安全约束：
    - 必须显式 ``--yes`` 且提供 ``--target`` 数据目录；否则抛 ``BackupRefusedError``；
    - 目标非空时默认拒绝；``--yes`` 时先把现有 ``library.sqlite3``/``covers``/``ebooks``
      存入同级的 ``<target>.pre-restore-<时间>`` 安全副本目录，再原子替换；
    - 先在暂存目录完整解压+校验（integrity_check、表计数、封面/电子书、sha256），
      校验通过后才触碰目标目录；中途失败尽力回滚；
    - 目标目录内其他文件（如 ``backups/``、盘点/配置等）保持不变。
    """
    settings = settings or get_settings()
    backup = Path(backup_path).expanduser()
    started = time.monotonic()
    now = datetime.now(timezone.utc)
    if target_dir is None or str(target_dir).strip() == "":
        raise BackupRefusedError("真实恢复必须显式指定 --target（数据目录，例如 app/backend/data）；仅做校验请使用 --drill")
    target = Path(target_dir).expanduser()
    try:
        task_target = target.resolve()
    except OSError as exc:
        raise BackupRefusedError(f"目标路径无效：{exc}") from exc
    if task_target == Path(task_target.anchor) or task_target == Path.home().resolve():
        raise BackupRefusedError("拒绝恢复到磁盘根目录或用户主目录")
    if not backup.is_file():
        raise BackupValidationError("备份文件不存在")
    if target.exists() and not target.is_dir():
        raise BackupRefusedError("恢复目标路径已存在且不是目录")
    existing = list(target.iterdir()) if target.is_dir() else []
    if not yes:
        if existing:
            raise BackupRefusedError(
                "目标目录非空，默认拒绝覆盖。请先停止 API 与 worker 进程，确认备份可用后加 --yes 显式恢复"
            )
        raise BackupRefusedError("真实恢复需要显式 --yes 确认。请先停止 API 与 worker 进程，确认目标目录后重试")
    target = task_target
    target.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{target.name}.restore-staging-", dir=str(target.parent)))
    safety_dir: Path | None = None
    moved_old: list[tuple[Path, Path]] = []
    applied_dirs: list[str] = []
    db_replaced = False
    safety_had_db = False
    try:
        extracted = extract_backup_zip(backup, staging, require_empty=True)
        verification = _verify_restored(extracted)
        if not verification["ok"]:
            raise BackupValidationError("恢复包校验未通过：" + _verification_error(verification))
        manifest = extracted["manifest"]
        target.mkdir(parents=True, exist_ok=True)
        old_db = target / DATABASE_FILENAME
        old_covers = target / "covers"
        old_ebooks = target / "ebooks"
        has_old = old_db.exists() or old_covers.exists() or old_ebooks.exists()
        if has_old:
            ts_bj = now.astimezone(BEIJING_TZ).strftime("%Y%m%d-%H%M%S")
            safety_dir = _unique_path(target.parent / f"{target.name}.pre-restore-{ts_bj}")
            safety_dir.mkdir(parents=True, exist_ok=False)
            if old_db.exists():
                try:
                    _snapshot_sqlite(old_db, safety_dir / DATABASE_FILENAME)
                    safety_had_db = True
                except BackupError:
                    shutil.copy2(old_db, safety_dir / DATABASE_FILENAME)
                    safety_had_db = True
                    for suffix in ("-wal", "-shm"):
                        sidecar = target / f"{DATABASE_FILENAME}{suffix}"
                        if sidecar.is_file():
                            shutil.copy2(sidecar, safety_dir / f"{DATABASE_FILENAME}{suffix}")
            for name, old in (("covers", old_covers), ("ebooks", old_ebooks)):
                if old.exists():
                    saved = safety_dir / name
                    _move_path(old, saved)
                    moved_old.append((old, saved))
            shutil.copy2(staging / "manifest.json", safety_dir / "restore-manifest.json")
        # 旧库的 WAL/SHM/journal 必须清除，避免与新库混用
        for suffix in ("-wal", "-shm", "-journal"):
            stale = target / f"{DATABASE_FILENAME}{suffix}"
            try:
                if stale.is_file():
                    stale.unlink()
            except OSError:
                pass
        # 先标记已进入替换阶段，再执行移动：即使移动中途失败，回滚也会清理半成品并还原安全副本
        db_replaced = True
        _move_path(staging / "database" / DATABASE_FILENAME, old_db)
        for name in ("covers", "ebooks"):
            staged = staging / name
            dest = target / name
            if dest.exists() or dest.is_symlink():
                # 旧目录应已移入安全副本；若此时又出现，说明仍有进程在写入，直接中止并回滚
                raise BackupError(
                    f"目标目录在恢复过程中出现 {name}（可能有 API/worker 仍在写入）；请停止写入后重试"
                )
            applied_dirs.append(name)
            _move_path(staged, dest)
        restored_at = datetime.now(timezone.utc)
        target_is_data_dir = False
        try:
            target_is_data_dir = target == Path(settings.data_path).expanduser().resolve()
        except OSError:
            target_is_data_dir = False
        result: dict[str, Any] = {
            "mode": "restore",
            "ok": True,
            "applied": True,
            "at": _iso_utc(now),
            "at_local": _iso_local(now),
            "restored_at": _iso_utc(restored_at),
            "restored_at_local": _iso_local(restored_at),
            "backup_filename": backup.name,
            "backup_path": str(backup),
            "backup_created_at": manifest.get("created_at"),
            "backup_kind": manifest.get("kind"),
            "target": str(target),
            "safety_dir": str(safety_dir) if safety_dir is not None else None,
            "target_is_current_data_dir": target_is_data_dir,
            "integrity_check": verification["integrity_check"],
            "counts": verification["counts_actual"],
            "counts_match": verification["counts_match"],
            "covers": verification["covers"],
            "ebooks": verification["ebooks"],
            "db_sha256_match": verification["db_sha256_match"],
            "files_verified": extracted["files_verified"],
            "duration_ms": int((time.monotonic() - started) * 1000),
        }
        result["message"] = (
            f"恢复完成：{backup.name} → {target}；SQLite integrity_check=ok，表计数一致"
            f"（{len(verification['counts_actual'])} 张表），封面 {verification['covers']['actual']} 个、"
            f"电子书 {verification['ebooks']['actual']} 个"
            + (f"；原数据安全副本：{safety_dir}" if safety_dir is not None else "")
        )
        if record:
            try:
                record_restore_drill(result, backup_dir=backup.parent, settings=settings, field="last_restore")
                result["recorded"] = True
            except Exception as exc:  # noqa: BLE001
                result["recorded"] = False
                result["record_error"] = f"{type(exc).__name__}: {exc}"
                logger.warning("写回真实恢复记录失败 backup_dir=%s err=%s", backup.parent, type(exc).__name__)
        logger.info(
            "restore completed backup=%s target=%s safety_dir=%s tables=%s covers=%s ebooks=%s",
            backup.name,
            target,
            safety_dir,
            len(verification["counts_actual"]),
            verification["covers"]["actual"],
            verification["ebooks"]["actual"],
        )
        return result
    except Exception:
        if safety_dir is not None:
            _rollback_restore(
                target,
                safety_dir,
                moved_old=moved_old,
                applied_dirs=applied_dirs,
                db_replaced=db_replaced,
                safety_had_db=safety_had_db,
            )
        raise
    finally:
        shutil.rmtree(staging, ignore_errors=True)
