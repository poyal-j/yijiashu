"""V1.1 杂志/期刊支持：977 开头 EAN-13（ISSN 条码）可入库、查重，但不自动 AI 查询。"""
from __future__ import annotations

import uuid

from sqlalchemy import func, select

from app.constants import INFO_PENDING
from app.db import SessionLocal
from app.models import AuditLog, Copy, Edition, Job
from tests.conftest import CSRF
from tests.test_api_flow import new_session, scan
from tests.test_import_export import TEMPLATE_COLUMNS, _commit, _csv_bytes, _row

# 校验位已计算（977 + ISSN 7 位 + 期号 2 位 + 校验位）
SERIAL_SCAN = "9771000123457"
SERIAL_IMPORT = "9771673084567"
SERIAL_WISHLIST = "9770250012344"


def test_977_periodical_scan_creates_edition_without_ai_lookup(auth_client, db):
    """977 期刊条码可入库、可查重；不创建 AI 查询任务、不消耗预算；不提供联网刷新。"""
    c = auth_client
    sid = new_session(c, "continuous", "A01")
    r = scan(c, sid, SERIAL_SCAN)
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["action"] == "created" and data["duplicate"] is False
    assert data["serial_barcode"] is True and data["lookup_skipped"] is True
    assert data["job"] is None and data["budget_paused"] is False
    assert data["edition"]["isbn13"] == SERIAL_SCAN
    assert data["edition"]["isbn10"] is None
    assert data["edition"]["info_status"] == INFO_PENDING
    assert data["copy"]["shelf_level_code"] == "A01"
    edition_id = data["edition"]["id"]

    db.expire_all()
    edition = db.scalar(select(Edition).where(Edition.isbn13 == SERIAL_SCAN))
    assert edition is not None and edition.id == edition_id
    assert edition.info_status == INFO_PENDING
    assert edition.auto_filled is False
    assert db.scalar(select(func.count(Job.id))) == 0
    assert db.scalar(select(func.count(Copy.id)).where(Copy.edition_id == edition_id)) == 1
    audit = db.scalar(
        select(AuditLog).where(AuditLog.action == "scan.create", AuditLog.entity_id == edition_id).order_by(AuditLog.id.desc())
    )
    assert audit is not None and audit.after_json["serial_barcode"] is True
    assert audit.after_json["lookup_skipped"] is True and audit.after_json["job_id"] is None

    # 本地查重接口：977 条码有效、识别为已收藏
    chk = c.get("/api/scan/check", params={"isbn": SERIAL_SCAN}).json()
    assert chk["valid"] is True and chk["exists"] is True
    assert chk["on_shelf_count"] == 1

    # 重复扫描：走重复流程，不重复建书/加复本、不建查询任务
    r2 = scan(c, sid, SERIAL_SCAN)
    assert r2.status_code == 200, r2.text
    dup = r2.json()
    assert dup["duplicate"] is True and dup["serial_barcode"] is True
    assert dup["job"] is None and dup["edition"]["id"] == edition_id
    db.expire_all()
    assert db.scalar(select(func.count(Edition.id)).where(Edition.isbn13 == SERIAL_SCAN)) == 1
    assert db.scalar(select(func.count(Copy.id)).where(Copy.edition_id == edition_id)) == 1
    assert db.scalar(select(func.count(Job.id))) == 0

    # 977 不支持自动联网查询：刷新接口明确拒绝（不产生任务/费用）
    refresh = c.post(f"/api/editions/{edition_id}/refresh", headers=CSRF)
    assert refresh.status_code == 422, refresh.text
    assert refresh.json()["code"] == "SERIAL_NO_LOOKUP"
    db.expire_all()
    assert db.scalar(select(func.count(Job.id))) == 0

    # 手工编辑仍可完善资料
    edit = c.patch(
        f"/api/editions/{edition_id}",
        json={"title": "中国医院管理杂志 2026年第1期", "publisher": "中国医院管理杂志社", "publish_date": "2026-01"},
        headers=CSRF,
    )
    assert edit.status_code == 200, edit.text
    db.expire_all()
    updated = db.get(Edition, edition_id)
    assert updated is not None and updated.title == "中国医院管理杂志 2026年第1期"
    assert updated.isbn13 == SERIAL_SCAN


def test_977_periodical_import_skips_lookup_and_is_idempotent_by_barcode(auth_client, db):
    """CSV 导入 977 期刊条码：新建书目/复本，不建查询任务；再次导入同条码追加复本。"""
    c = auth_client
    rows = [
        TEMPLATE_COLUMNS,
        _row(isbn=SERIAL_IMPORT, title="中国卫生质量管理 2026年第2期", shelf="C01", copies="2"),
    ]
    r = _commit(c, _csv_bytes(rows), filename="期刊导入.csv", default_shelf_code="C01")
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["summary"]["created_editions"] == 1
    assert data["summary"]["lookup_jobs_queued"] == 0
    assert data["summary"]["budget_paused_rows"] == 0
    row = data["results"][0]
    assert row["action"] == "created" and row["lookup_job_id"] is None
    assert row["serial_barcode"] is True and row["lookup_skipped"] is True
    assert "期刊" in row["message"]
    edition_id = row["edition_id"]
    db.expire_all()
    edition = db.get(Edition, edition_id)
    assert edition.isbn13 == SERIAL_IMPORT and edition.info_status == INFO_PENDING
    assert db.scalar(select(func.count(Job.id))) == 0
    assert db.scalar(select(func.count(Copy.id)).where(Copy.edition_id == edition_id)) == 2

    # 再次导入同一条码：追加复本，不新建书目、不建任务
    rows2 = [TEMPLATE_COLUMNS, _row(isbn=SERIAL_IMPORT, title="试图覆盖", shelf="C01", copies="1")]
    r2 = _commit(c, _csv_bytes(rows2), filename="期刊导入2.csv", default_shelf_code="C01")
    assert r2.status_code == 200, r2.text
    d2 = r2.json()
    assert d2["summary"]["created_editions"] == 0 and d2["summary"]["lookup_jobs_queued"] == 0
    row2 = d2["results"][0]
    assert row2["action"] == "appended_copies" and row2["edition_id"] == edition_id
    db.expire_all()
    assert db.scalar(select(func.count(Edition.id)).where(Edition.isbn13 == SERIAL_IMPORT)) == 1
    assert db.scalar(select(func.count(Copy.id)).where(Copy.edition_id == edition_id)) == 3
    assert db.scalar(select(func.count(Job.id))) == 0


def test_977_periodical_wishlist_convert_creates_edition_without_lookup(auth_client, db):
    """想买清单转馆藏也接受 977 期刊条码：新建书目并入库，不自动查询。"""
    c = auth_client
    w = c.post(
        "/api/discover/wishlist",
        json={"title": "中国医疗管理科学 2026年第1期", "isbn13": SERIAL_WISHLIST, "publisher": "中国医疗管理科学杂志社"},
        headers=CSRF,
    )
    assert w.status_code == 200, w.text
    item_id = w.json()["item"]["id"]
    assert c.patch(f"/api/discover/wishlist/{item_id}", json={"status": "purchased"}, headers=CSRF).status_code == 200
    r = c.post(f"/api/discover/wishlist/{item_id}/convert", json={"shelf_level_code": "A02"}, headers=CSRF)
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["created"] is True and data["linked_existing"] is False
    assert data["edition"]["isbn13"] == SERIAL_WISHLIST
    assert data["copy"]["shelf_level_code"] == "A02"
    edition_id = data["edition"]["id"]
    db.expire_all()
    edition = db.get(Edition, edition_id)
    assert edition is not None and edition.isbn13 == SERIAL_WISHLIST
    assert edition.info_status == INFO_PENDING
    assert db.scalar(select(func.count(Job.id))) == 0
    assert db.scalar(select(func.count(Copy.id)).where(Copy.edition_id == edition_id)) == 1
