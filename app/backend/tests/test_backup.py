"""每日备份 / 恢复演练测试（V1.0 补齐）。

全部使用隔离临时库与临时目录，不触碰 ``app/backend/data`` 真实数据，也不执行任何真实恢复。
覆盖：
- 备份 zip / manifest / 内容（含 SQLite WAL 一致性快照、不打包 -wal/-shm、sha256、文件清单）；
- 保留天数清理（只清理白名单 backup-*.zip，不误删历史 sqlite 副本）；
- 状态读取（last_backup/recent/last_restore_drill/schedule/backup_dir/contents）与 manifest 丢失兜底；
- 备份 API 鉴权 / CSRF / 手动执行 / 下载 / 审计 / 禁用 409 / 无恢复入口；
- worker 自动到期判断（mock 时间：未到点/到点/补做/当日已备份/手动已备份/禁用/失败重试）；
- 恢复演练（--drill）服务校验：SQLite integrity_check、表计数、封面/电子书、sha256、
  写回原备份目录 manifest、篡改/路径穿越拒绝、保留显式演练目录；
- 真实恢复（仅临时目标目录）：默认拒绝覆盖、--yes 后安全副本与替换、其他文件保留；
- CLI 脚本（backup_now.py / restore_backup.py）经 subprocess 端到端验证。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import zipfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import select

from app import worker
from app.config import Settings, get_settings
from app.db import SessionLocal
from app.main import app
from app.models import AuditLog
from app.services import backup as backup_service
from tests.conftest import CSRF

BACKEND_DIR = Path(__file__).resolve().parents[1]
APP_SCRIPTS = BACKEND_DIR.parent / "scripts"
BACKEND_SCRIPTS = BACKEND_DIR / "scripts"
TZ_BJ = timezone(timedelta(hours=8))
# 2026-12-17 08:00 UTC = 北京时间 2026-12-17 16:00
NOW = datetime(2026, 12, 17, 8, 0, 0, tzinfo=timezone.utc)

COVER_1 = b"\xff\xd8cover-one"
COVER_2 = b"\xff\xd8cover-two-longer"
EBOOK_1 = b"%PDF-1.4 ebook-one"


# ---------------------------------------------------------------------------
# 测试辅助
# ---------------------------------------------------------------------------
def _init_db(db_path: Path) -> None:
    """创建最小业务库：editions(2) + copies(3)。"""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE editions (id INTEGER PRIMARY KEY, title TEXT)")
        conn.execute("CREATE TABLE copies (id INTEGER PRIMARY KEY, edition_id INTEGER)")
        conn.execute("INSERT INTO editions(title) VALUES ('第一本'), ('第二本')")
        conn.execute("INSERT INTO copies(edition_id) VALUES (1), (1), (2)")
        conn.commit()
    finally:
        conn.close()


def _add_media(data_dir: Path) -> None:
    (data_dir / "covers").mkdir(parents=True, exist_ok=True)
    (data_dir / "ebooks").mkdir(parents=True, exist_ok=True)
    (data_dir / "covers" / "cover_1.jpg").write_bytes(COVER_1)
    (data_dir / "covers" / "cover_2.jpg").write_bytes(COVER_2)
    (data_dir / "ebooks" / "book_1.pdf").write_bytes(EBOOK_1)


def _make_settings(
    base: Path,
    *,
    name: str = "data",
    keep_days: int = 14,
    enabled: bool = True,
    hour: int = 3,
    media: bool = True,
) -> Settings:
    data_dir = base / name
    _init_db(data_dir / "library.sqlite3")
    if media:
        _add_media(data_dir)
    return Settings(
        _env_file=None,
        app_env="test",
        data_dir=str(data_dir),
        database_url=f"sqlite:///{(data_dir / 'library.sqlite3').as_posix()}",
        backup_dir=str(base / f"{name}-backups"),
        backup_enabled=enabled,
        backup_hour=hour,
        backup_keep_days=keep_days,
    )


def _api_settings(tmp_path: Path) -> Settings:
    """基于 pytest 隔离库的配置，仅替换 data_dir（封面/电子书）与 backup_dir。"""
    base = get_settings()
    data_dir = tmp_path / "api-data"
    (data_dir / "covers").mkdir(parents=True, exist_ok=True)
    (data_dir / "ebooks").mkdir(parents=True, exist_ok=True)
    (data_dir / "covers" / "cover_1.jpg").write_bytes(b"\xff\xd8api-cover")
    (data_dir / "ebooks" / "book_1.pdf").write_bytes(b"%PDF-1.4 api-ebook")
    return base.model_copy(
        update={
            "data_dir": str(data_dir),
            "backup_dir": str(tmp_path / "api-backups"),
            "backup_enabled": True,
            "backup_hour": 3,
            "backup_keep_days": 14,
        }
    )


def _read_zip(zip_path: Path) -> tuple[dict[str, bytes], dict]:
    with zipfile.ZipFile(zip_path, "r") as zf:
        entries = {info.filename: zf.read(info) for info in zf.infolist()}
    manifest = json.loads(entries["manifest.json"].decode("utf-8"))
    return entries, manifest


def _rewrite_zip(
    source: Path,
    destination: Path,
    *,
    mutate_manifest=None,
    replace: dict[str, bytes] | None = None,
) -> None:
    with zipfile.ZipFile(source, "r") as zin:
        items = [(info.filename, zin.read(info.filename)) for info in zin.infolist()]
    with zipfile.ZipFile(destination, "w", zipfile.ZIP_DEFLATED) as zout:
        for name, data in items:
            if replace and name in replace:
                data = replace[name]
            if mutate_manifest is not None and name == "manifest.json":
                manifest = json.loads(data.decode("utf-8"))
                mutate_manifest(manifest)
                data = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")
            zout.writestr(name, data)


def _backup_zip(settings: Settings, *, now: datetime = NOW, actor_name: str = "测试员") -> tuple[str, Path]:
    summary = backup_service.create_backup(
        kind="manual",
        reason="test",
        actor_id=7,
        actor_name=actor_name,
        settings=settings,
        now=now,
    )
    return summary["filename"], Path(settings.backup_path) / summary["filename"]


def _run_cli(args: list[str], *, cwd: Path, env: dict[str, str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        args,
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
    )


def _cli_env(root: Path, data_dir: Path, backup_dir: Path) -> dict[str, str]:
    env = os.environ.copy()
    env.update(
        {
            "APP_ENV": "test",
            "DATA_DIR": str(data_dir),
            "DATABASE_URL": f"sqlite:///{(data_dir / 'library.sqlite3').as_posix()}",
            "BACKUP_DIR": str(backup_dir),
            "BACKUP_ENABLED": "true",
            "BACKUP_HOUR": "3",
            "BACKUP_KEEP_DAYS": "14",
            "AUTO_SEED": "false",
            "PYTHONIOENCODING": "utf-8",
            "PYTHONUTF8": "1",
        }
    )
    return env


@pytest.fixture()
def override_settings():
    """把 API 路由的 get_settings 依赖替换为隔离配置；测试结束清理。"""
    applied: list[Settings] = []

    def _apply(custom: Settings) -> Settings:
        app.dependency_overrides[get_settings] = lambda: custom
        applied.append(custom)
        return custom

    yield _apply
    app.dependency_overrides.pop(get_settings, None)


# ---------------------------------------------------------------------------
# 1. 备份生成：zip / manifest / 内容 / WAL 一致性
# ---------------------------------------------------------------------------
def test_create_backup_snapshot_zip_manifest_and_wal(tmp_path):
    data_dir = tmp_path / "data"
    (data_dir / "covers").mkdir(parents=True)
    (data_dir / "ebooks").mkdir(parents=True)
    db_path = data_dir / "library.sqlite3"

    # 源库：WAL 模式 + 关闭自动 checkpoint，保持连接打开 → 已提交数据仍在 -wal 中
    keep = sqlite3.connect(str(db_path))
    try:
        keep.execute("PRAGMA journal_mode=WAL")
        keep.execute("PRAGMA wal_autocheckpoint=0")
        keep.execute("CREATE TABLE editions (id INTEGER PRIMARY KEY, title TEXT)")
        keep.execute("CREATE TABLE copies (id INTEGER PRIMARY KEY, edition_id INTEGER)")
        keep.executemany("INSERT INTO editions(title) VALUES (?)", [("第一本",), ("第二本",), ("第三本",)])
        keep.executemany("INSERT INTO copies(edition_id) VALUES (?)", [(1,), (1,), (2,), (3,)])
        keep.commit()
        wal_path = data_dir / "library.sqlite3-wal"
        assert wal_path.is_file() and wal_path.stat().st_size > 0

        (data_dir / "covers" / "cover_1.jpg").write_bytes(COVER_1)
        (data_dir / "covers" / "cover_2.jpg").write_bytes(COVER_2)
        (data_dir / "ebooks" / "book_1.pdf").write_bytes(EBOOK_1)

        settings = Settings(
            _env_file=None,
            app_env="test",
            data_dir=str(data_dir),
            database_url=f"sqlite:///{db_path.as_posix()}",
            backup_dir=str(tmp_path / "backups"),
            backup_enabled=True,
            backup_hour=3,
            backup_keep_days=14,
        )
        summary = backup_service.create_backup(
            kind="manual",
            reason="test",
            actor_id=7,
            actor_name="测试员",
            settings=settings,
            now=NOW,
        )
        # 快照之后继续写入源库，验证备份是独立快照
        keep.execute("INSERT INTO editions(title) VALUES ('快照之后')")
        keep.commit()
    finally:
        keep.close()

    assert summary["filename"] == "backup-20261217-160000.zip"
    assert summary["kind"] == "manual"
    assert summary["actor_id"] == 7 and summary["actor_name"] == "测试员"
    assert summary["reason"] == "test"
    assert summary["created_at"] == "2026-12-17T08:00:00+00:00"
    assert summary["created_at_local"] == "2026-12-17T16:00:00+08:00"
    assert summary["files_count"] == 4
    assert summary["contents"]["counts"] == {"copies": 4, "editions": 3}
    assert summary["contents"]["covers"] == {"count": 2, "size_bytes": len(COVER_1) + len(COVER_2)}
    assert summary["contents"]["ebooks"] == {"count": 1, "size_bytes": len(EBOOK_1)}
    assert summary["download_url"] == f"/api/backup/download/{summary['filename']}"
    assert summary["removed"] == []
    assert summary["backup_dir"] == str(settings.backup_path.resolve())

    zip_path = settings.backup_path / summary["filename"]
    assert zip_path.is_file() and zip_path.stat().st_size == summary["size_bytes"]
    entries, manifest = _read_zip(zip_path)

    # zip 内容与路径：database + covers + ebooks + manifest；不得出现 -wal/-shm
    assert set(entries) == {
        "database/library.sqlite3",
        "covers/cover_1.jpg",
        "covers/cover_2.jpg",
        "ebooks/book_1.pdf",
        "manifest.json",
    }
    assert not any("wal" in name.lower() or "shm" in name.lower() for name in entries)

    # manifest 元数据
    assert manifest["format"] == "yijiashu-backup"
    assert manifest["format_version"] == 1
    assert manifest["app_version"]
    assert manifest["kind"] == "manual" and manifest["reason"] == "test"
    assert manifest["actor_id"] == 7 and manifest["actor_name"] == "测试员"
    assert manifest["created_at"] == summary["created_at"]
    assert manifest["created_at_local"] == summary["created_at_local"]
    assert manifest["timezone"] == "Asia/Shanghai"
    assert manifest["filename"] == summary["filename"]
    assert manifest["contents"]["counts"] == {"copies": 4, "editions": 3}
    assert manifest["contents"]["db_sha256"] == hashlib.sha256(entries["database/library.sqlite3"]).hexdigest()

    # 文件清单 sha256/size 与 zip 实际内容逐一吻合，且 covers/ebooks 子清单自洽
    by_path = {item["path"]: item for item in manifest["files"]}
    assert set(by_path) == set(entries) - {"manifest.json"}
    for path, item in by_path.items():
        assert item["size_bytes"] == len(entries[path])
        assert item["sha256"] == hashlib.sha256(entries[path]).hexdigest()
    assert [item["path"] for item in manifest["contents"]["covers"]["files"]] == ["covers/cover_1.jpg", "covers/cover_2.jpg"]
    assert [item["path"] for item in manifest["contents"]["ebooks"]["files"]] == ["ebooks/book_1.pdf"]
    assert manifest["contents"]["covers"]["size_bytes"] == len(COVER_1) + len(COVER_2)
    assert manifest["contents"]["ebooks"]["size_bytes"] == len(EBOOK_1)

    # 快照独立可读：含 WAL 中已提交数据（3 本/4 册），不含快照后的第 4 本；单文件模式、完整性强
    snap_path = tmp_path / "snapshot_extracted.sqlite3"
    snap_path.write_bytes(entries["database/library.sqlite3"])
    conn = sqlite3.connect(str(snap_path))
    try:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "delete"
        assert conn.execute("SELECT COUNT(*) FROM editions").fetchone()[0] == 3
        assert conn.execute("SELECT COUNT(*) FROM copies").fetchone()[0] == 4
    finally:
        conn.close()

    # 源库当前已是 4 本（证明快照未随后续写入变化）
    src = sqlite3.connect(str(db_path))
    try:
        assert src.execute("SELECT COUNT(*) FROM editions").fetchone()[0] == 4
    finally:
        src.close()

    # 目录内无临时文件残留
    leftovers = [p.name for p in settings.backup_path.iterdir() if ".tmp-" in p.name]
    assert leftovers == []


def test_backup_and_drill_with_empty_covers_and_ebooks(tmp_path):
    """真实环境常见：ebooks 为空目录 → 仍应成功备份/演练，恢复后保留空 covers/ebooks 目录。"""
    settings = _make_settings(tmp_path, name="empty", media=False)
    summary = backup_service.create_backup(kind="manual", actor_name="t", settings=settings, now=NOW)
    assert summary["contents"]["counts"] == {"copies": 3, "editions": 2}
    assert summary["contents"]["covers"] == {"count": 0, "size_bytes": 0}
    assert summary["contents"]["ebooks"] == {"count": 0, "size_bytes": 0}
    assert summary["files_count"] == 1
    entries, manifest = _read_zip(settings.backup_path / summary["filename"])
    assert set(entries) == {"database/library.sqlite3", "manifest.json"}
    assert [item["path"] for item in manifest["files"]] == ["database/library.sqlite3"]
    assert manifest["contents"]["covers"]["files"] == []
    assert manifest["contents"]["ebooks"]["files"] == []

    record = backup_service.run_restore_drill(settings.backup_path / summary["filename"], settings=settings)
    assert record["ok"] is True
    assert record["covers"]["expected"] == 0 and record["covers"]["actual"] == 0 and record["covers"]["match"] is True
    assert record["ebooks"]["expected"] == 0 and record["ebooks"]["actual"] == 0 and record["ebooks"]["match"] is True
    assert record["files_verified"] == 1

    out = tmp_path / "empty-drill"
    record2 = backup_service.run_restore_drill(settings.backup_path / summary["filename"], out, settings=settings)
    assert record2["ok"] is True
    assert (out / "covers").is_dir() and list((out / "covers").iterdir()) == []
    assert (out / "ebooks").is_dir() and list((out / "ebooks").iterdir()) == []


# ---------------------------------------------------------------------------
# 2. 保留天数清理 + 历史
# ---------------------------------------------------------------------------
def test_backup_retention_cleanup_and_history(tmp_path):
    settings = _make_settings(tmp_path, keep_days=20)
    backup_dir = settings.backup_path
    backup_dir.mkdir(parents=True, exist_ok=True)
    legacy_db = backup_dir / "library-before-p0-close-20261217.sqlite3"
    legacy_db.write_bytes(b"legacy-manual-copy")
    notes = backup_dir / "notes.txt"
    notes.write_text("不要删我", encoding="utf-8")
    odd = backup_dir / "backup-not-a-real-date.zip"
    odd.write_bytes(b"not-a-backup")

    old1 = backup_service.create_backup(kind="manual", actor_name="t", settings=settings, now=NOW - timedelta(days=30))
    # old2 创建时 old1 恰好 20 天（边界：保留）
    old2 = backup_service.create_backup(kind="manual", actor_name="t", settings=settings, now=NOW - timedelta(days=20))
    assert old2["removed"] == []
    assert (backup_dir / old1["filename"]).is_file()

    # latest 创建时 old1 已 30 天 → 清理；old2 恰好 20 天 → 保留
    latest = backup_service.create_backup(kind="manual", actor_name="t", settings=settings, now=NOW)
    assert latest["removed"] == [old1["filename"]]
    assert not (backup_dir / old1["filename"]).exists()
    assert (backup_dir / old2["filename"]).is_file()
    assert (backup_dir / latest["filename"]).is_file()

    # 非白名单文件一律不动
    assert legacy_db.read_bytes() == b"legacy-manual-copy"
    assert notes.read_text(encoding="utf-8") == "不要删我"
    assert odd.read_bytes() == b"not-a-backup"

    history = backup_service.load_history(settings)
    assert history["format"] == "yijiashu-backup-manifest"
    assert [run["filename"] for run in history["runs"]] == [latest["filename"], old2["filename"]]
    assert history["last_restore_drill"] is None

    status = backup_service.get_status(settings, now=NOW)
    assert status["last_backup"]["filename"] == latest["filename"]
    assert [run["filename"] for run in status["recent"]] == [latest["filename"], old2["filename"]]
    assert status["last_backup"]["exists"] is True

    # keep_days<=0：不清理
    keep_all = _make_settings(tmp_path, name="keepall", keep_days=0)
    keep_all.backup_path.mkdir(parents=True, exist_ok=True)
    ancient = backup_service.create_backup(kind="manual", settings=keep_all, now=NOW - timedelta(days=60))
    newest = backup_service.create_backup(kind="manual", settings=keep_all, now=NOW)
    assert newest["removed"] == []
    assert (keep_all.backup_path / ancient["filename"]).is_file()
    assert [run["filename"] for run in backup_service.load_history(keep_all)["runs"]] == [
        newest["filename"],
        ancient["filename"],
    ]


def test_concurrent_backups_serialize_and_manifest_stays_valid(tmp_path):
    """并发调用（同进程线程 + 跨进程文件锁）串行化：同秒冲突自动加后缀，manifest 不被写坏。"""
    settings = _make_settings(tmp_path)
    settings.backup_path.mkdir(parents=True, exist_ok=True)
    results: list[dict] = []
    errors: list[BaseException] = []

    def run_one(i: int) -> None:
        try:
            results.append(
                backup_service.create_backup(kind="manual", actor_name=f"并发{i}", settings=settings, now=NOW)
            )
        except BaseException as exc:  # noqa: BLE001 - 线程内收集错误
            errors.append(exc)

    threads = [threading.Thread(target=run_one, args=(i,)) for i in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=120)

    assert not errors, errors
    assert len(results) == 2
    names = sorted(item["filename"] for item in results)
    assert names == ["backup-20261217-160000-2.zip", "backup-20261217-160000.zip"]
    assert len(list(settings.backup_path.glob("backup-*.zip"))) == 2

    history = backup_service.load_history(settings)
    assert sorted(run["filename"] for run in history["runs"]) == names
    for path in settings.backup_path.glob("backup-*.zip"):
        info = backup_service.validate_backup_zip(path)
        assert info["manifest"]["filename"] == path.name
    status = backup_service.get_status(settings)
    assert sorted(run["filename"] for run in status["recent"]) == names
    assert [p.name for p in settings.backup_path.iterdir() if ".tmp-" in p.name] == []


# ---------------------------------------------------------------------------
# 3. 状态读取 / 兜底 / 日期判定
# ---------------------------------------------------------------------------
def test_status_schedule_recent_and_manifest_fallback(tmp_path):
    settings = _make_settings(tmp_path)
    backup_dir = settings.backup_path
    backup_dir.mkdir(parents=True, exist_ok=True)

    # 北京 2026-12-17 16:00 备份
    b1 = backup_service.create_backup(kind="manual", actor_name="小林", settings=settings, now=NOW)
    status = backup_service.get_status(settings, now=datetime(2026, 12, 17, 18, 0, tzinfo=timezone.utc))
    assert status["enabled"] is True
    assert status["backup_dir"] == str(backup_dir.resolve())
    assert status["backup_dir_exists"] is True
    assert status["schedule"]["hour"] == 3
    assert status["schedule"]["keep_days"] == 14
    assert status["schedule"]["timezone"] == "Asia/Shanghai"
    assert status["schedule"]["enabled"] is True
    assert "03:00" in status["schedule"]["label"]
    # 18:00 UTC = 北京次日 02:00 → 下次 03:00 北京时间 = 19:00 UTC
    assert status["schedule"]["next_run_at"] == "2026-12-17T19:00:00+00:00"
    assert status["last_backup"]["filename"] == b1["filename"]
    assert status["last_backup"]["actor_name"] == "小林"
    assert status["last_backup"]["contents"]["counts"] == {"copies": 3, "editions": 2}
    assert status["last_backup"]["contents"]["covers"]["count"] == 2
    assert status["last_backup"]["contents"]["ebooks"]["count"] == 1
    assert status["last_backup"]["download_url"] == f"/api/backup/download/{b1['filename']}"
    assert status["last_restore_drill"] is None
    assert [run["filename"] for run in status["recent"]] == [b1["filename"]]
    assert status["contents"]["includes"] == ["database", "covers", "ebooks", "manifest.json"]
    assert status["contents"]["covers"]["count"] == 2
    assert status["contents"]["ebooks"]["count"] == 1
    assert status["contents"]["database"] == "database/library.sqlite3"

    assert backup_service.has_backup_for_local_date(date(2026, 12, 17), settings) is True
    assert backup_service.has_backup_for_local_date(date(2026, 12, 18), settings) is False

    # 北京时间 2026-12-18 03:00 备份（UTC 19:00）
    b2 = backup_service.create_backup(
        kind="auto", actor_name="系统", settings=settings, now=datetime(2026, 12, 17, 19, 0, tzinfo=timezone.utc)
    )
    assert backup_service.has_backup_for_local_date(date(2026, 12, 18), settings) is True
    status = backup_service.get_status(settings, now=datetime(2026, 12, 17, 19, 30, tzinfo=timezone.utc))
    assert status["last_backup"]["filename"] == b2["filename"]
    assert [run["filename"] for run in status["recent"]] == [b2["filename"], b1["filename"]]
    # 19:30 UTC = 北京次日 03:30 → 下次为 2026-12-19 03:00 北京 = 2026-12-18 19:00 UTC
    assert status["schedule"]["next_run_at"] == "2026-12-18T19:00:00+00:00"

    # 禁用状态：仍可读历史，但 next_run_at=None
    disabled_status = backup_service.get_status(settings.model_copy(update={"backup_enabled": False}))
    assert disabled_status["enabled"] is False
    assert disabled_status["schedule"]["enabled"] is False
    assert disabled_status["schedule"]["next_run_at"] is None
    assert disabled_status["last_backup"]["filename"] == b2["filename"]

    # manifest 丢失：从 zip 内 manifest.json 兜底重建最近备份
    (backup_dir / "backup_manifest.json").unlink()
    status = backup_service.get_status(settings)
    assert status["last_backup"]["filename"] == b2["filename"]
    assert [run["filename"] for run in status["recent"]] == [b2["filename"], b1["filename"]]
    assert status["last_backup"]["contents"]["counts"] == {"copies": 3, "editions": 2}
    assert backup_service.has_backup_for_local_date(date(2026, 12, 18), settings) is True

    # 最新 zip 被删除：last_backup 回退到上一份
    (backup_dir / b2["filename"]).unlink()
    status = backup_service.get_status(settings)
    assert status["last_backup"]["filename"] == b1["filename"]
    assert [run["filename"] for run in status["recent"]] == [b1["filename"]]

    # 全部删除：空状态
    (backup_dir / b1["filename"]).unlink()
    status = backup_service.get_status(settings)
    assert status["last_backup"] is None and status["recent"] == []
    assert backup_service.has_backup_for_local_date(date(2026, 12, 17), settings) is False


# ---------------------------------------------------------------------------
# 4. API：鉴权 / CSRF / 执行 / 审计 / 下载 / 禁用 / 无恢复入口
# ---------------------------------------------------------------------------
def test_backup_api_requires_login_and_csrf(client, override_settings, tmp_path):
    custom = override_settings(_api_settings(tmp_path))
    assert custom.backup_enabled is True

    assert client.get("/api/backup/status").status_code == 401
    assert client.get("/api/backup/download/backup-20260101-000000.zip").status_code == 401

    # 未登录但带 CSRF：鉴权 401
    r = client.post("/api/backup/run", headers=CSRF)
    assert r.status_code == 401
    # 未登录且无 CSRF：中间件先拒绝 403
    r = client.post("/api/backup/run")
    assert r.status_code == 403
    assert r.json()["code"] == "CSRF_FAILED"


def test_backup_api_run_download_status_audit_and_disabled(auth_client, db, tmp_path, override_settings):
    custom = override_settings(_api_settings(tmp_path))
    c = auth_client

    # 状态：尚未备份
    r = c.get("/api/backup/status")
    assert r.status_code == 200, r.text
    status = r.json()
    assert status["enabled"] is True
    assert status["last_backup"] is None and status["recent"] == [] and status["last_restore_drill"] is None
    assert status["backup_dir"] == str(custom.backup_path.resolve())
    assert status["contents"]["covers"]["count"] == 1
    assert status["contents"]["ebooks"]["count"] == 1

    # 下载白名单/路径校验：不存在、非白名单（含历史 sqlite 副本）均 404
    custom.backup_path.mkdir(parents=True, exist_ok=True)
    (custom.backup_path / "library-before-manual-entry-20261217.sqlite3").write_bytes(b"legacy")
    assert c.get("/api/backup/download/not-a-backup.zip").status_code == 404
    assert c.get("/api/backup/download/backup-20200101-000000.zip").status_code == 404
    assert c.get("/api/backup/download/library-before-manual-entry-20261217.sqlite3").status_code == 404
    r = c.get("/api/backup/download/..%2F..%2Fdata%2Flibrary.sqlite3")
    assert r.status_code in {400, 404}
    r = c.get("/api/backup/download/backup-20261217-160000.zip%2F..%2F..%2Ffoo")
    assert r.status_code in {400, 404}

    # 登录但缺 CSRF → 403
    r = c.post("/api/backup/run")
    assert r.status_code == 403
    assert r.json()["code"] == "CSRF_FAILED"

    # 手动执行备份
    r = c.post("/api/backup/run", headers=CSRF)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["message"] == "备份完成"
    backup = body["backup"]
    assert re.fullmatch(r"backup-\d{8}-\d{6}(?:-\d{1,3})?\.zip", backup["filename"])
    assert backup["kind"] == "manual" and backup["reason"] == "api"
    assert backup["actor_name"] == "小林"
    assert backup["contents"]["covers"] == {"count": 1, "size_bytes": len(b"\xff\xd8api-cover")}
    assert backup["contents"]["ebooks"] == {"count": 1, "size_bytes": len(b"%PDF-1.4 api-ebook")}
    counts = backup["contents"]["counts"]
    assert counts["users"] >= 1 and "editions" in counts and "audit_logs" in counts
    assert "removed" in backup
    zip_path = custom.backup_path / backup["filename"]
    assert zip_path.is_file()

    # 状态更新
    status = c.get("/api/backup/status").json()
    assert status["last_backup"]["filename"] == backup["filename"]
    assert status["recent"][0]["filename"] == backup["filename"]
    assert status["last_backup"]["download_url"] == f"/api/backup/download/{backup['filename']}"
    assert status["last_backup"]["exists"] is True

    # 下载：attachment zip，字节与磁盘一致
    r = c.get(f"/api/backup/download/{backup['filename']}")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/zip")
    disposition = r.headers["content-disposition"]
    assert "attachment" in disposition and backup["filename"] in disposition
    assert int(r.headers["content-length"]) == zip_path.stat().st_size == len(r.content)
    assert r.content[:2] == b"PK"
    assert "no-store" in r.headers.get("cache-control", "")
    assert r.headers.get("x-content-type-options") == "nosniff"

    # 审计 backup.create
    with SessionLocal() as s:
        logs = s.scalars(select(AuditLog).where(AuditLog.action == "backup.create")).all()
    assert len(logs) == 1
    log = logs[0]
    assert log.entity_type == "backup" and log.entity_id is None
    assert log.actor_id is not None and log.request_id
    assert log.after_json["filename"] == backup["filename"]
    assert log.after_json["kind"] == "manual"
    assert log.after_json["counts"]["users"] == counts["users"]
    assert log.after_json["covers"]["count"] == 1 and log.after_json["ebooks"]["count"] == 1

    # 网页端不提供恢复覆盖入口
    assert c.post("/api/backup/restore", headers=CSRF).status_code in {404, 405}
    assert c.get("/api/backup/restore").status_code in {404, 405}
    assert not any("restore" in getattr(route, "path", "") for route in app.routes)

    # 禁用后：status 仍 200（enabled=false）；run/download 409
    disabled = custom.model_copy(update={"backup_enabled": False})
    override_settings(disabled)
    status = c.get("/api/backup/status").json()
    assert status["enabled"] is False
    assert status["schedule"]["enabled"] is False and status["schedule"]["next_run_at"] is None
    r = c.post("/api/backup/run", headers=CSRF)
    assert r.status_code == 409 and r.json()["code"] == "BACKUP_DISABLED"
    r = c.get(f"/api/backup/download/{backup['filename']}")
    assert r.status_code == 409 and r.json()["code"] == "BACKUP_DISABLED"
    # 未产生新备份/新审计
    assert len(list(custom.backup_path.glob("backup-*.zip"))) == 1
    with SessionLocal() as s:
        assert len(s.scalars(select(AuditLog).where(AuditLog.action == "backup.create")).all()) == 1


# ---------------------------------------------------------------------------
# 5. worker：自动到期判断（mock 时间）
# ---------------------------------------------------------------------------
def test_worker_scheduled_backup_due_logic(tmp_path, caplog):
    # 北京时间 2026-12-17 02:59 = UTC 2026-12-16 18:59
    t_before = datetime(2026, 12, 16, 18, 59, 0, tzinfo=timezone.utc)
    t_due = datetime(2026, 12, 16, 19, 0, 0, tzinfo=timezone.utc)  # 北京 03:00
    t_later = datetime(2026, 12, 17, 2, 0, 0, tzinfo=timezone.utc)  # 北京 10:00
    t_next_day = datetime(2026, 12, 17, 19, 0, 0, tzinfo=timezone.utc)  # 北京 12-18 03:00

    settings = _make_settings(tmp_path)
    settings.backup_path.mkdir(parents=True, exist_ok=True)

    # 未到点
    res = worker.maybe_run_scheduled_backup(now=t_before, settings=settings)
    assert res["ran"] is False and res["reason"] == "not_due"
    assert list(settings.backup_path.glob("backup-*.zip")) == []

    # 到点且当日未备份 → 执行
    res = worker.maybe_run_scheduled_backup(now=t_due, settings=settings)
    assert res["ran"] is True and res["reason"] == "scheduled", res
    summary = res["backup"]
    assert summary["filename"] == "backup-20261217-030000.zip"
    assert summary["kind"] == "auto" and summary["reason"] == "scheduled"
    assert summary["actor_name"] == "系统" and summary["actor_id"] is None
    assert summary["created_at"] == "2026-12-16T19:00:00+00:00"
    assert summary["created_at_local"] == "2026-12-17T03:00:00+08:00"
    entries, manifest = _read_zip(settings.backup_path / summary["filename"])
    assert manifest["kind"] == "auto" and manifest["actor_name"] == "系统" and manifest["actor_id"] is None
    assert backup_service.has_backup_for_local_date(date(2026, 12, 17), settings) is True
    assert backup_service.has_backup_for_local_date(date(2026, 12, 16), settings) is False

    # 当日已备份 → 不重复
    res = worker.maybe_run_scheduled_backup(now=t_later, settings=settings)
    assert res["ran"] is False and res["reason"] == "already_done"
    assert len(list(settings.backup_path.glob("backup-*.zip"))) == 1

    # 次日到点 → 再执行
    res = worker.maybe_run_scheduled_backup(now=t_next_day, settings=settings)
    assert res["ran"] is True and res["backup"]["filename"] == "backup-20261218-030000.zip"
    assert len(list(settings.backup_path.glob("backup-*.zip"))) == 2

    # 启动补做：北京时间 10:00（已过 03:00）启动且当日尚未备份 → 立即补做
    catchup = _make_settings(tmp_path, name="catchup")
    catchup.backup_path.mkdir(parents=True, exist_ok=True)
    res = worker.maybe_run_scheduled_backup(now=t_later, settings=catchup)
    assert res["ran"] is True and res["backup"]["filename"] == "backup-20261217-100000.zip"
    assert res["backup"]["kind"] == "auto"

    # 手动备份也算“当日已备份”（例如 01:00 手动、03:30 自动检查 → 跳过）
    manual_settings = _make_settings(tmp_path, name="manual-day")
    manual_settings.backup_path.mkdir(parents=True, exist_ok=True)
    manual = backup_service.create_backup(
        kind="manual",
        actor_name="小林",
        settings=manual_settings,
        now=datetime(2026, 12, 16, 17, 0, 0, tzinfo=timezone.utc),  # 北京 12-17 01:00
    )
    res = worker.maybe_run_scheduled_backup(
        now=datetime(2026, 12, 16, 19, 30, 0, tzinfo=timezone.utc),  # 北京 12-17 03:30
        settings=manual_settings,
    )
    assert res["ran"] is False and res["reason"] == "already_done"
    assert [p.name for p in manual_settings.backup_path.glob("backup-*.zip")] == [manual["filename"]]

    # 禁用 → 不执行
    disabled = _make_settings(tmp_path, name="disabled", enabled=False)
    res = worker.maybe_run_scheduled_backup(now=t_due, settings=disabled)
    assert res["ran"] is False and res["reason"] == "disabled"
    assert not disabled.backup_path.exists() or list(disabled.backup_path.glob("backup-*.zip")) == []

    # UTC 跨日边界：2026-12-17 18:59 UTC = 北京 12-18 02:59（未到点）；19:00 UTC = 03:00（到点）
    boundary = _make_settings(tmp_path, name="boundary")
    boundary.backup_path.mkdir(parents=True, exist_ok=True)
    res = worker.maybe_run_scheduled_backup(
        now=datetime(2026, 12, 17, 18, 59, 0, tzinfo=timezone.utc), settings=boundary
    )
    assert res["ran"] is False and res["reason"] == "not_due"
    res = worker.maybe_run_scheduled_backup(
        now=datetime(2026, 12, 17, 19, 0, 0, tzinfo=timezone.utc), settings=boundary
    )
    assert res["ran"] is True and res["backup"]["filename"] == "backup-20261218-030000.zip"
    assert res["local_date"] == "2026-12-18"

    # 失败：记录错误、不抛异常、不产生 zip；下一轮可重试成功
    fail_settings = _make_settings(tmp_path, name="fail")
    fail_settings.backup_path.mkdir(parents=True, exist_ok=True)
    calls: list[dict] = []

    def boom(**kwargs):
        calls.append(kwargs)
        raise RuntimeError("disk full")

    res = worker.maybe_run_scheduled_backup(now=t_due, settings=fail_settings, create_backup_fn=boom)
    assert res["ran"] is False and res["reason"] == "error"
    assert "disk full" in res["error"]
    assert "自动备份失败" in caplog.text
    assert calls and calls[0]["kind"] == "auto" and calls[0]["actor_name"] == "系统"
    assert calls[0]["reason"] == "scheduled" and calls[0]["now"] == t_due
    assert list(fail_settings.backup_path.glob("backup-*.zip")) == []

    res = worker.maybe_run_scheduled_backup(now=t_due + timedelta(minutes=1), settings=fail_settings)
    assert res["ran"] is True and res["backup"]["kind"] == "auto"
    assert len(list(fail_settings.backup_path.glob("backup-*.zip"))) == 1


def test_worker_run_forever_backup_errors_do_not_block_queries(monkeypatch, tmp_path, caplog):
    settings = _make_settings(tmp_path, name="worker")
    stop_event = threading.Event()
    query_calls: list[dict] = []
    backup_calls: list[dict] = []

    def fake_run_once(**kwargs):
        query_calls.append(kwargs)
        if len(query_calls) >= 2:
            stop_event.set()
        return []

    def fake_backup(**kwargs):
        backup_calls.append(kwargs)
        raise RuntimeError("backup exploded")

    monkeypatch.setattr(worker, "run_once", fake_run_once)
    monkeypatch.setattr(worker, "maybe_run_scheduled_backup", fake_backup)
    monkeypatch.setattr(worker.time, "sleep", lambda *a, **k: None)

    old_int = signal.getsignal(signal.SIGINT)
    old_term = signal.getsignal(signal.SIGTERM)
    try:
        worker.run_forever(
            settings=settings,
            session_factory=lambda: None,
            poll_interval=0.2,
            stop_event=stop_event,
            backup_check_interval=0.0,
        )
    finally:
        signal.signal(signal.SIGINT, old_int)
        signal.signal(signal.SIGTERM, old_term)

    # 备份线程抛错被吞掉并记录日志；查询轮询继续执行
    assert len(backup_calls) >= 1
    assert len(query_calls) >= 2
    assert stop_event.is_set()
    assert "自动备份检查异常" in caplog.text


# ---------------------------------------------------------------------------
# 6. 恢复演练（服务 + 写回 manifest + 篡改/路径穿越拒绝）
# ---------------------------------------------------------------------------
def test_restore_drill_service_verifies_and_writes_manifest(tmp_path):
    settings = _make_settings(tmp_path)
    filename, zip_path = _backup_zip(settings)

    # 轻量校验
    info = backup_service.validate_backup_zip(zip_path)
    assert info["member_count"] == 5
    assert info["manifest"]["filename"] == filename

    # 默认：系统临时目录演练，结束清理；写回 last_restore_drill
    record = backup_service.run_restore_drill(zip_path, settings=settings)
    assert record["ok"] is True, record
    assert record["recorded"] is True
    assert record["integrity_check"] == "ok" and record["integrity_ok"] is True
    assert record["counts_expected"] == {"copies": 3, "editions": 2}
    assert record["counts_actual"] == {"copies": 3, "editions": 2}
    assert record["counts_match"] is True
    assert record["covers"] == {
        "expected": 2,
        "actual": 2,
        "match": True,
        "missing": [],
        "extra": [],
        "size_mismatch": [],
        "sha_mismatch": [],
    }
    assert record["ebooks"] == {
        "expected": 1,
        "actual": 1,
        "match": True,
        "missing": [],
        "extra": [],
        "size_mismatch": [],
        "sha_mismatch": [],
    }
    assert record["db_sha256_match"] is True
    assert record["files_verified"] == 4
    assert record["backup_filename"] == filename
    assert record["target_removed"] is True and "target" not in record
    assert "恢复演练通过" in record["message"]

    history = backup_service.load_history(settings)
    assert history["last_restore_drill"]["ok"] is True
    assert history["last_restore_drill"]["backup_filename"] == filename
    assert history["last_restore_drill"]["integrity_check"] == "ok"
    assert [run["filename"] for run in history["runs"]] == [filename]
    assert backup_service.get_status(settings)["last_restore_drill"]["ok"] is True

    # 后续新备份不得清掉 last_restore_drill
    newest = backup_service.create_backup(
        kind="auto", actor_name="系统", settings=settings, now=NOW + timedelta(hours=1)
    )
    history = backup_service.load_history(settings)
    assert [run["filename"] for run in history["runs"]] == [newest["filename"], filename]
    assert history["last_restore_drill"]["ok"] is True
    assert history["last_restore_drill"]["backup_filename"] == filename

    # 显式空目录演练：保留目录，便于人工查看恢复结果
    out_dir = tmp_path / "drill-out"
    record2 = backup_service.run_restore_drill(zip_path, out_dir, settings=settings)
    assert record2["ok"] is True and record2["target_kept"] is True
    assert record2["target"] == str(out_dir)
    assert (out_dir / "database" / "library.sqlite3").is_file()
    assert (out_dir / "manifest.json").is_file()
    assert (out_dir / "covers" / "cover_1.jpg").read_bytes() == COVER_1
    assert (out_dir / "covers" / "cover_2.jpg").read_bytes() == COVER_2
    assert (out_dir / "ebooks" / "book_1.pdf").read_bytes() == EBOOK_1
    conn = sqlite3.connect(str(out_dir / "database" / "library.sqlite3"))
    try:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute("SELECT COUNT(*) FROM editions").fetchone()[0] == 2
        assert conn.execute("SELECT COUNT(*) FROM copies").fetchone()[0] == 3
    finally:
        conn.close()

    # 非空目录拒绝（不改动目录内任何文件，包括形似 data 的 covers/ebooks/数据库），失败记录仍写回
    nonempty = tmp_path / "drill-nonempty"
    (nonempty / "covers").mkdir(parents=True)
    (nonempty / "ebooks").mkdir(parents=True)
    (nonempty / "covers" / "old.jpg").write_bytes(b"old-cover")
    (nonempty / "ebooks" / "old.pdf").write_bytes(b"old-ebook")
    (nonempty / "keep.txt").write_text("不要动", encoding="utf-8")
    old_conn = sqlite3.connect(str(nonempty / "library.sqlite3"))
    old_conn.execute("CREATE TABLE old_only (x INTEGER)")
    old_conn.execute("INSERT INTO old_only VALUES (1)")
    old_conn.commit()
    old_conn.close()
    record3 = backup_service.run_restore_drill(zip_path, nonempty, settings=settings)
    assert record3["ok"] is False and "非空" in record3["error"]
    assert (nonempty / "keep.txt").read_text(encoding="utf-8") == "不要动"
    assert (nonempty / "covers" / "old.jpg").read_bytes() == b"old-cover"
    assert (nonempty / "ebooks" / "old.pdf").read_bytes() == b"old-ebook"
    assert (nonempty / "library.sqlite3").is_file()
    assert record3.get("target_removed") is not True
    assert record3["recorded"] is True
    assert backup_service.load_history(settings)["last_restore_drill"]["ok"] is False

    # 复制到其他目录演练：记录写回“原备份所在目录”，不覆盖配置备份目录的 manifest
    copied_dir = tmp_path / "copied"
    copied_dir.mkdir()
    copied_zip = copied_dir / filename
    shutil.copy2(zip_path, copied_zip)
    record4 = backup_service.run_restore_drill(copied_zip, settings=settings)
    assert record4["ok"] is True and record4["recorded"] is True
    copied_history = backup_service.load_history(backup_dir=copied_dir)
    assert copied_history["last_restore_drill"]["ok"] is True
    assert copied_history["last_restore_drill"]["backup_filename"] == filename
    assert backup_service.load_history(settings)["last_restore_drill"]["ok"] is False

    # 非空目标拒绝解压
    with pytest.raises(backup_service.BackupError):
        backup_service.extract_backup_zip(zip_path, nonempty)


def test_restore_validation_rejects_tampering_and_path_traversal(tmp_path):
    settings = _make_settings(tmp_path)
    filename, zip_path = _backup_zip(settings)

    # 1) 文件内容被篡改（同长度替换封面字节）：sha256 不一致 → 演练失败，原备份不受影响
    tamper_dir = tmp_path / "tamper"
    tamper_dir.mkdir()
    tampered = tamper_dir / filename
    bad_cover = COVER_1[:-1] + bytes([COVER_1[-1] ^ 0xFF])
    _rewrite_zip(zip_path, tampered, replace={"covers/cover_1.jpg": bad_cover})
    record = backup_service.run_restore_drill(tampered, settings=settings)
    assert record["ok"] is False
    assert "sha256" in record["error"]
    assert record["recorded"] is True
    assert backup_service.load_history(backup_dir=tamper_dir)["last_restore_drill"]["ok"] is False
    assert backup_service.load_history(settings)["last_restore_drill"] is None
    assert zip_path.is_file()

    # 2) manifest 表计数被改大：SQLite 完整但计数不一致 → 演练失败
    count_dir = tmp_path / "tamper-count"
    count_dir.mkdir()
    tampered_count = count_dir / filename

    def bump_counts(manifest: dict) -> None:
        manifest["contents"]["counts"]["editions"] = 999

    _rewrite_zip(zip_path, tampered_count, mutate_manifest=bump_counts)
    record = backup_service.run_restore_drill(tampered_count, settings=settings)
    assert record["ok"] is False
    assert "表计数不一致" in record["error"] and "editions" in record["error"]
    assert record["integrity_ok"] is True and record["counts_match"] is False
    assert record["recorded"] is True
    assert backup_service.load_history(backup_dir=count_dir)["last_restore_drill"]["ok"] is False

    # 3) 路径穿越 zip：拒绝且不会写出目标目录之外
    evil_dir = tmp_path / "evil"
    evil_dir.mkdir()
    evil_zip = evil_dir / "evil.zip"
    with zipfile.ZipFile(evil_zip, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("../evil.txt", "evil")
        zf.writestr("manifest.json", "{}")
    with pytest.raises(backup_service.BackupValidationError):
        backup_service.validate_backup_zip(evil_zip)
    evil_target = tmp_path / "evil-target"
    record = backup_service.run_restore_drill(evil_zip, evil_target, settings=settings)
    assert record["ok"] is False
    assert "非法路径" in record["error"] or "不允许" in record["error"]
    assert not (tmp_path / "evil.txt").exists()
    assert not evil_target.exists()
    assert record["recorded"] is True
    assert backup_service.load_history(backup_dir=evil_dir)["last_restore_drill"]["ok"] is False

    # 4) 非 zip 文件 / 不存在的备份
    garbage = tmp_path / "garbage.zip"
    garbage.write_bytes(b"not a zip")
    record = backup_service.run_restore_drill(garbage, settings=settings)
    assert record["ok"] is False and record["recorded"] is True
    assert "zip" in record["error"].lower() or "备份" in record["error"]
    missing = backup_service.run_restore_drill(tmp_path / "missing.zip", settings=settings)
    assert missing["ok"] is False and missing["recorded"] is False


# ---------------------------------------------------------------------------
# 7. 真实恢复：默认拒绝覆盖；--yes 后安全副本 + 替换；仅临时目标
# ---------------------------------------------------------------------------
def test_restore_backup_refuses_without_yes_then_safely_replaces_target(tmp_path):
    settings = _make_settings(tmp_path)
    filename, zip_path = _backup_zip(settings)

    target = tmp_path / "restore-target"
    (target / "covers").mkdir(parents=True)
    (target / "ebooks").mkdir(parents=True)
    old_conn = sqlite3.connect(str(target / "library.sqlite3"))
    old_conn.execute("CREATE TABLE old_only (x INTEGER)")
    old_conn.execute("INSERT INTO old_only VALUES (42)")
    old_conn.commit()
    old_conn.close()
    (target / "covers" / "old.jpg").write_bytes(b"old-cover")
    (target / "keep.txt").write_text("keep me", encoding="utf-8")

    # 默认拒绝：没有 --yes，即使目标非空也不改任何文件
    with pytest.raises(backup_service.BackupRefusedError) as exc_info:
        backup_service.restore_backup(zip_path, target, yes=False, settings=settings)
    assert "默认拒绝覆盖" in str(exc_info.value)
    assert (target / "keep.txt").read_text(encoding="utf-8") == "keep me"
    assert (target / "covers" / "old.jpg").read_bytes() == b"old-cover"
    check = sqlite3.connect(str(target / "library.sqlite3"))
    try:
        assert check.execute("SELECT x FROM old_only").fetchone()[0] == 42
    finally:
        check.close()

    # 缺少 --target 或不存在的目标路径 → 拒绝
    with pytest.raises(backup_service.BackupRefusedError):
        backup_service.restore_backup(zip_path, None, yes=True, settings=settings)
    with pytest.raises(backup_service.BackupRefusedError):
        backup_service.restore_backup(zip_path, tmp_path / "nope" / "deeper", yes=False, settings=settings)

    # 空目录 + 无 --yes：仍需显式确认
    empty_target = tmp_path / "empty-target"
    empty_target.mkdir()
    with pytest.raises(backup_service.BackupRefusedError) as exc_info:
        backup_service.restore_backup(zip_path, empty_target, yes=False, settings=settings)
    assert "--yes" in str(exc_info.value)
    assert list(empty_target.iterdir()) == []

    # --yes：替换数据库/封面/电子书，旧数据进入 pre-restore 安全副本，其他文件保留
    result = backup_service.restore_backup(zip_path, target, yes=True, settings=settings)
    assert result["ok"] is True and result["applied"] is True
    assert result["counts"] == {"copies": 3, "editions": 2}
    assert result["counts_match"] is True
    assert result["integrity_check"] == "ok"
    assert result["covers"]["match"] is True and result["ebooks"]["match"] is True
    assert result["safety_dir"]
    safety_dir = Path(result["safety_dir"])
    assert safety_dir.is_dir() and safety_dir.parent == target.parent
    assert safety_dir.name.startswith("restore-target.pre-restore-")
    # 目标内容：新库/新封面/新电子书；keep.txt 保留；旧封面不再出现在目标
    assert (target / "library.sqlite3").is_file()
    assert (target / "covers" / "cover_1.jpg").read_bytes() == COVER_1
    assert (target / "covers" / "cover_2.jpg").read_bytes() == COVER_2
    assert not (target / "covers" / "old.jpg").exists()
    assert (target / "ebooks" / "book_1.pdf").read_bytes() == EBOOK_1
    assert (target / "keep.txt").read_text(encoding="utf-8") == "keep me"
    restored = sqlite3.connect(str(target / "library.sqlite3"))
    try:
        assert restored.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert restored.execute("SELECT COUNT(*) FROM editions").fetchone()[0] == 2
        assert restored.execute("SELECT COUNT(*) FROM copies").fetchone()[0] == 3
        tables = {row[0] for row in restored.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "old_only" not in tables
    finally:
        restored.close()
    # 安全副本：旧库（含 old_only）、旧封面、restore-manifest.json
    assert (safety_dir / "library.sqlite3").is_file()
    old_saved = sqlite3.connect(str(safety_dir / "library.sqlite3"))
    try:
        assert old_saved.execute("SELECT x FROM old_only").fetchone()[0] == 42
    finally:
        old_saved.close()
    assert (safety_dir / "covers" / "old.jpg").read_bytes() == b"old-cover"
    assert (safety_dir / "restore-manifest.json").is_file()
    assert (safety_dir / "ebooks").is_dir()
    # 恢复记录写回备份目录 manifest 的 last_restore，而非 last_restore_drill
    history = backup_service.load_history(settings)
    assert history["last_restore"]["ok"] is True
    assert history["last_restore"]["backup_filename"] == filename
    assert history["last_restore_drill"] is None

    # 恢复到全新空目录（无旧数据）：--yes 即可，无安全副本
    fresh = tmp_path / "fresh-target"
    result2 = backup_service.restore_backup(zip_path, fresh, yes=True, settings=settings)
    assert result2["ok"] is True and result2["safety_dir"] is None
    assert (fresh / "library.sqlite3").is_file()
    assert (fresh / "covers" / "cover_1.jpg").read_bytes() == COVER_1


def test_restore_backup_rolls_back_when_apply_fails_midway(tmp_path, monkeypatch):
    """真实恢复中途失败（模拟电子书目录移入失败）：已替换的数据库/封面回滚为旧数据，安全副本保留。"""
    settings = _make_settings(tmp_path)
    _filename, zip_path = _backup_zip(settings)

    target = tmp_path / "rollback-target"
    (target / "covers").mkdir(parents=True)
    (target / "ebooks").mkdir(parents=True)
    old_conn = sqlite3.connect(str(target / "library.sqlite3"))
    old_conn.execute("CREATE TABLE old_only (x INTEGER)")
    old_conn.execute("INSERT INTO old_only VALUES (42)")
    old_conn.commit()
    old_conn.close()
    (target / "covers" / "old.jpg").write_bytes(b"old-cover")
    (target / "ebooks" / "old.pdf").write_bytes(b"old-ebook")

    real_move = backup_service._move_path

    def flaky_move(source, destination):
        # 只让“暂存目录 → 目标 ebooks”这一步失败（此时 DB、covers 已替换）
        source_path = Path(source)
        dest_path = Path(destination)
        if dest_path == target / "ebooks" and ".restore-staging-" in str(source_path.parent):
            raise OSError("simulated move failure")
        return real_move(source_path, dest_path)

    monkeypatch.setattr(backup_service, "_move_path", flaky_move)
    with pytest.raises(OSError):
        backup_service.restore_backup(zip_path, target, yes=True, settings=settings)

    # 回滚后目标恢复为旧数据，无新备份内容残留
    assert (target / "covers" / "old.jpg").read_bytes() == b"old-cover"
    assert not (target / "covers" / "cover_1.jpg").exists()
    assert (target / "ebooks" / "old.pdf").read_bytes() == b"old-ebook"
    assert not (target / "ebooks" / "book_1.pdf").exists()
    conn = sqlite3.connect(str(target / "library.sqlite3"))
    try:
        assert conn.execute("SELECT x FROM old_only").fetchone()[0] == 42
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "editions" not in tables
    finally:
        conn.close()
    # 安全副本保留；暂存目录已清理；失败不写 last_restore / last_restore_drill
    safety_dirs = list(tmp_path.glob("rollback-target.pre-restore-*"))
    assert len(safety_dirs) == 1
    assert (safety_dirs[0] / "restore-manifest.json").is_file()
    assert (safety_dirs[0] / "library.sqlite3").is_file()
    assert [p.name for p in tmp_path.iterdir() if ".restore-staging-" in p.name] == []
    history = backup_service.load_history(settings)
    assert history.get("last_restore") is None
    assert history["last_restore_drill"] is None


# ---------------------------------------------------------------------------
# 8. CLI 脚本端到端（backup_now.py / restore_backup.py）
# ---------------------------------------------------------------------------
def test_cli_backup_drill_and_restore_scripts(tmp_path):
    root = tmp_path / "cli"
    data_dir = root / "data"
    data_dir.mkdir(parents=True)
    db_path = data_dir / "library.sqlite3"
    _init_db(db_path)
    _add_media(data_dir)
    backup_dir = root / "backups"
    env = _cli_env(root, data_dir, backup_dir)

    # 1) 手动备份（项目根 app/scripts 兼容入口；cwd 在临时目录，验证不依赖当前工作目录）
    proc = _run_cli(
        [sys.executable, str(APP_SCRIPTS / "backup_now.py"), "--kind", "manual", "--json"],
        cwd=root,
        env=env,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    backup = json.loads(proc.stdout)
    assert re.fullmatch(r"backup-\d{8}-\d{6}(?:-\d{1,3})?\.zip", backup["filename"])
    assert backup["kind"] == "manual" and backup["actor_name"] == "命令行"
    assert backup["contents"]["counts"] == {"copies": 3, "editions": 2}
    assert backup["contents"]["covers"]["count"] == 2 and backup["contents"]["ebooks"]["count"] == 1
    zip_path = backup_dir / backup["filename"]
    assert zip_path.is_file()
    history_path = backup_dir / "backup_manifest.json"
    assert history_path.is_file()
    assert [run["filename"] for run in json.loads(history_path.read_text(encoding="utf-8"))["runs"]] == [backup["filename"]]

    # 2) 恢复演练（app/backend/scripts 实现入口）
    proc = _run_cli(
        [sys.executable, str(BACKEND_SCRIPTS / "restore_backup.py"), "--backup", str(zip_path), "--drill", "--json"],
        cwd=root,
        env=env,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    drill = json.loads(proc.stdout)
    assert drill["ok"] is True and drill["recorded"] is True
    assert drill["integrity_check"] == "ok" and drill["counts_match"] is True
    assert drill["covers"]["actual"] == 2 and drill["ebooks"]["actual"] == 1
    assert drill["db_sha256_match"] is True
    drill_history = json.loads(history_path.read_text(encoding="utf-8"))
    assert drill_history["last_restore_drill"]["ok"] is True
    assert drill_history["last_restore_drill"]["backup_filename"] == backup["filename"]

    # 3) 真实恢复：缺 --target / 缺 --yes 均拒绝（退出码 2），不动目标
    proc = _run_cli(
        [sys.executable, str(BACKEND_SCRIPTS / "restore_backup.py"), "--backup", str(zip_path), "--yes"],
        cwd=root,
        env=env,
    )
    assert proc.returncode == 2
    assert "已拒绝恢复" in proc.stderr

    target = root / "restore-target"
    (target / "covers").mkdir(parents=True)
    (target / "ebooks").mkdir(parents=True)
    old_conn = sqlite3.connect(str(target / "library.sqlite3"))
    old_conn.execute("CREATE TABLE old_only (x INTEGER)")
    old_conn.execute("INSERT INTO old_only VALUES (7)")
    old_conn.commit()
    old_conn.close()
    (target / "covers" / "old.jpg").write_bytes(b"old-cover")
    (target / "keep.txt").write_text("keep me", encoding="utf-8")

    proc = _run_cli(
        [sys.executable, str(APP_SCRIPTS / "restore_backup.py"), "--backup", str(zip_path), "--target", str(target)],
        cwd=root,
        env=env,
    )
    assert proc.returncode == 2
    assert "已拒绝恢复" in proc.stderr
    assert (target / "keep.txt").read_text(encoding="utf-8") == "keep me"
    assert (target / "covers" / "old.jpg").read_bytes() == b"old-cover"

    # 4) --target + --yes：安全恢复并保留旧数据安全副本
    proc = _run_cli(
        [
            sys.executable,
            str(APP_SCRIPTS / "restore_backup.py"),
            "--backup",
            str(zip_path),
            "--target",
            str(target),
            "--yes",
            "--json",
        ],
        cwd=root,
        env=env,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    restored = json.loads(proc.stdout)
    assert restored["ok"] is True and restored["applied"] is True
    assert restored["target"] == str(target.resolve())
    assert restored["counts"] == {"copies": 3, "editions": 2}
    assert restored["covers"]["match"] is True and restored["ebooks"]["match"] is True
    safety_dir = Path(restored["safety_dir"])
    assert safety_dir.is_dir()
    assert (safety_dir / "library.sqlite3").is_file()
    assert (safety_dir / "covers" / "old.jpg").read_bytes() == b"old-cover"
    assert (target / "keep.txt").read_text(encoding="utf-8") == "keep me"
    assert (target / "covers" / "cover_1.jpg").read_bytes() == COVER_1
    assert not (target / "covers" / "old.jpg").exists()
    restored_conn = sqlite3.connect(str(target / "library.sqlite3"))
    try:
        assert restored_conn.execute("SELECT COUNT(*) FROM editions").fetchone()[0] == 2
        assert restored_conn.execute("SELECT COUNT(*) FROM copies").fetchone()[0] == 3
        tables = {row[0] for row in restored_conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "old_only" not in tables
    finally:
        restored_conn.close()
    assert (target / "ebooks" / "book_1.pdf").read_bytes() == EBOOK_1
    # 真实恢复写 last_restore（不覆盖 last_restore_drill）
    final_history = json.loads(history_path.read_text(encoding="utf-8"))
    assert final_history["last_restore"]["ok"] is True
    assert final_history["last_restore_drill"]["ok"] is True

    # 5) 人读摘要输出（非 --json）：包含备份完成与文件名
    proc = _run_cli(
        [sys.executable, str(APP_SCRIPTS / "backup_now.py"), "--kind", "manual"],
        cwd=root,
        env=env,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert "备份完成：" in proc.stdout and "backup-" in proc.stdout
    assert "旧备份清理" in proc.stdout


def test_cross_process_concurrent_backups_do_not_corrupt_manifest(tmp_path):
    """模拟 API 手动备份与 worker/计划任务并发（不同进程）：文件锁串行化，manifest 不丢/不坏。"""
    root = tmp_path / "conc"
    data_dir = root / "data"
    data_dir.mkdir(parents=True)
    db_path = data_dir / "library.sqlite3"
    _init_db(db_path)
    _add_media(data_dir)
    backup_dir = root / "backups"
    env = _cli_env(root, data_dir, backup_dir)
    script = APP_SCRIPTS / "backup_now.py"
    procs = [
        subprocess.Popen(
            [sys.executable, str(script), "--kind", "manual", "--json", "--actor-name", f"并发进程{i}"],
            cwd=str(root),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        for i in range(3)
    ]
    outputs = [proc.communicate(timeout=180) for proc in procs]
    summaries = []
    for proc, (stdout, stderr) in zip(procs, outputs):
        assert proc.returncode == 0, f"stdout={stdout}\nstderr={stderr}"
        summaries.append(json.loads(stdout))
    names = {summary["filename"] for summary in summaries}
    assert len(names) == 3
    assert len({summary["actor_name"] for summary in summaries}) == 3
    assert names == {p.name for p in backup_dir.glob("backup-*.zip")}
    assert [p.name for p in backup_dir.iterdir() if ".tmp-" in p.name] == []

    history = json.loads((backup_dir / "backup_manifest.json").read_text(encoding="utf-8"))
    assert len(history["runs"]) == 3
    assert {run["filename"] for run in history["runs"]} == names
    for name in names:
        info = backup_service.validate_backup_zip(backup_dir / name)
        assert info["manifest"]["filename"] == name
        assert info["manifest"]["contents"]["counts"] == {"copies": 3, "editions": 2}
