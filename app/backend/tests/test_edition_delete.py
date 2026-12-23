"""彻底删除书籍（edition delete）：文件/数据清理、层内重排、审计留存、P0/查询保护、ID 复用历史隔离。"""
from __future__ import annotations

import io
import uuid
from pathlib import Path

from PIL import Image
from sqlalchemy import func, select

from app.config import get_settings
from app.db import SessionLocal, utcnow
from app.models import (
    AiUsage,
    AuditLog,
    Copy,
    EbookFile,
    Edition,
    EditionContributor,
    EditionTag,
    Job,
    LookupResult,
    P0Batch,
    P0Sample,
    ScanEntry,
    ScanSession,
    User,
)
from tests.conftest import CSRF, login

SHELF = "A05"


def _lin(db) -> User:
    return db.scalar(select(User).where(User.username == "lin"))


def _manual(client, title: str, shelf: str = SHELF, **extra):
    body = {
        "title": title,
        "authors": [{"name": "测试作者", "role": "作者"}],
        "publisher": "测试出版社",
        "publish_date": "2024-01",
        "edition_statement": "第1版",
        "shelf_level_code": shelf,
        "tags": ["删除测试"],
    }
    body.update(extra)
    r = client.post("/api/editions/manual", json=body, headers=CSRF)
    assert r.status_code == 200, r.text
    return r.json()


def _delete(client, edition_id: int, confirm: str = "删除", headers=CSRF):
    """Starlette TestClient.delete 不接受 json 参数，统一用 request("DELETE", ...)。"""
    return client.request("DELETE", f"/api/editions/{edition_id}", json={"confirm": confirm}, headers=headers)


def _jpeg_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (240, 360), (60, 120, 90)).save(buf, format="JPEG")
    return buf.getvalue()


def _add_ebook(client, edition_id: int, name: str = "删除测试.pdf"):
    r = client.post(
        f"/api/editions/{edition_id}/ebooks",
        files={"file": (name, b"%PDF-1.4\n% delete test\n%%EOF\n", "application/pdf")},
        headers=CSRF,
    )
    assert r.status_code == 200, r.text
    return r.json()["ebook"]


def _add_cover(client, edition_id: int):
    r = client.post(
        f"/api/editions/{edition_id}/cover",
        files={"file": ("cover.jpg", _jpeg_bytes(), "image/jpeg")},
        headers=CSRF,
    )
    assert r.status_code == 200, r.text
    return r.json()["edition"]


def _add_scan_entry(db, edition_id: int, copy_id: int, job_id: int | None = None) -> int:
    lin = _lin(db)
    sess = ScanSession(mode="continuous", target_level_code=SHELF, created_by=lin.id, started_at=utcnow())
    db.add(sess)
    db.flush()
    entry = ScanEntry(
        session_id=sess.id,
        client_uuid=f"delete-test-{uuid.uuid4().hex}",
        raw_barcode="9780000000001",
        isbn13="9780000000001",
        edition_id=edition_id,
        copy_id=copy_id,
        job_id=job_id,
        created_edition=True,
        result="created",
        scanned_at=utcnow(),
    )
    db.add(entry)
    db.commit()
    return entry.id


def test_delete_edition_removes_data_files_and_keeps_audit(auth_client, db):
    c = auth_client
    created = _manual(c, "ISBN 扫错的测试书")
    edition_id = created["edition"]["id"]
    copy1 = created["copy"]["id"]
    # 第二个复本（同 ISBN/书目），再卖出；并添加两本其他书用于验证 A05 重排
    r = c.post(
        f"/api/editions/{edition_id}/copies",
        json={"client_uuid": f"copy-{uuid.uuid4().hex}", "shelf_level_code": SHELF},
        headers=CSRF,
    )
    assert r.status_code == 200, r.text
    copy2 = r.json()["copy"]["id"]
    r = c.post(f"/api/copies/{copy2}/sell", json={"note": "测试卖出"}, headers=CSRF)
    assert r.status_code == 200, r.text
    other1 = _manual(c, "保留书 A")["edition"]["id"]
    other2 = _manual(c, "保留书 B")["edition"]["id"]

    # 封面 + 电子书 + 查询任务/结果 + AI 用量 + 扫码流水
    _add_cover(c, edition_id)
    _add_ebook(c, edition_id)
    with SessionLocal() as s:
        ebook_row = s.scalar(select(EbookFile).where(EbookFile.edition_id == edition_id))
        ebook_stored_name = ebook_row.stored_name
    job = Job(
        type="lookup",
        status="succeeded",
        target_type="edition",
        target_id=edition_id,
        payload_json={},
        attempts=1,
        max_attempts=3,
        run_after=utcnow(),
    )
    db.add(job)
    db.flush()
    lr = LookupResult(edition_id=edition_id, job_id=job.id, isbn13=None, provider="deepseek", mode="search_api", status="succeeded")
    db.add(lr)
    usage = AiUsage(
        job_id=job.id,
        edition_id=edition_id,
        provider="deepseek",
        model="test",
        purpose="lookup",
        budget_bucket="first_build",
        cost_estimate=0.01,
        price_snapshot_json={},
    )
    db.add(usage)
    db.commit()
    scan_entry_id = _add_scan_entry(db, edition_id, copy1, job.id)
    job_id = job.id
    usage_id = usage.id

    cover_file = Path(get_settings().covers_path) / f"cover_{edition_id}_test.jpg"
    cover_file.write_bytes(b"fake-cover-for-delete-test")
    ebook_file = Path(get_settings().ebooks_path) / ebook_stored_name
    assert ebook_file.is_file()

    # 详情提示可删除
    detail = c.get(f"/api/editions/{edition_id}").json()
    assert detail["can_delete"] is True and detail["delete_block_reason"] is None

    r = _delete(c, edition_id, "删除")
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["ok"] is True
    assert data["deleted"]["edition_id"] == edition_id
    assert data["deleted"]["title"] == "ISBN 扫错的测试书"
    assert data["deleted"]["copies"] == 2
    assert data["deleted"]["on_shelf"] == 1 and data["deleted"]["sold"] == 1
    assert data["deleted"]["ebooks"] == 1
    assert data["deleted"]["jobs"] == 1
    assert data["deleted"]["lookup_results"] == 1
    assert not cover_file.exists() and not ebook_file.exists()

    # 书目/复本/电子书/查询记录已清除
    assert c.get(f"/api/editions/{edition_id}").status_code == 404
    assert not any(item["id"] == edition_id for item in c.get("/api/editions", params={"page_size": 100}).json()["items"])
    with SessionLocal() as s:
        assert s.get(Edition, edition_id) is None
        assert s.scalars(select(Copy).where(Copy.edition_id == edition_id)).all() == []
        assert s.scalars(select(EbookFile).where(EbookFile.edition_id == edition_id)).all() == []
        assert s.scalars(select(LookupResult).where(LookupResult.edition_id == edition_id)).all() == []
        assert s.get(Job, job_id) is None
        assert s.scalars(select(EditionContributor).where(EditionContributor.edition_id == edition_id)).all() == []
        assert s.scalars(select(EditionTag).where(EditionTag.edition_id == edition_id)).all() == []
        # AI 用量保留（费用统计不丢），关联置空
        u = s.get(AiUsage, usage_id)
        assert u is not None and u.edition_id is None and u.job_id is None
        # 扫码流水保留原始条码，解除关联
        entry = s.get(ScanEntry, scan_entry_id)
        assert entry is not None and entry.edition_id is None and entry.copy_id is None and entry.job_id is None
        assert entry.raw_barcode == "9780000000001"

    # A05 剩余两本连续编号 1..2
    level = c.get(f"/api/shelves/levels/{SHELF}").json()
    assert [b["edition_id"] for b in level["books"]] == [other1, other2]
    assert [b["shelf_order"] for b in level["books"]] == [1, 2]

    # 审计：保留完整快照 + 中文摘要；全局历史可查、删除类目可筛
    with SessionLocal() as s:
        audit = s.scalar(select(AuditLog).where(AuditLog.action == "edition.delete", AuditLog.entity_id == edition_id))
        assert audit is not None and audit.actor_id is not None and audit.after_json["title"] == "ISBN 扫错的测试书"
        assert audit.before_json["edition"]["title"] == "ISBN 扫错的测试书"
        assert len(audit.before_json["copies"]) == 2
        assert audit.after_json["ebooks_deleted"] == 1
        assert audit.before_json["edition"]["authors"][0]["name"] == "测试作者"
    gh = c.get("/api/history", params={"action": "delete"}).json()["items"]
    hit = next(x for x in gh if x["action"] == "edition.delete" and x["entity_id"] == edition_id)
    assert hit["action_label"] == "彻底删除书籍"
    assert hit["edition_id"] is None and hit["edition_title"] == "ISBN 扫错的测试书"
    assert "彻底删除" in hit["summary"] and "不可恢复" in hit["summary"]
    assert hit["actor_name"] == "小林"
    assert c.get("/api/history", params={"action": "other"}).json()["items"] == [] or all(
        x["action"] != "edition.delete" for x in c.get("/api/history", params={"action": "other"}).json()["items"]
    )


def test_delete_requires_confirm_login_and_csrf(auth_client, db, client):
    edition_id = _manual(auth_client, "确认校验书")["edition"]["id"]
    edition2 = _manual(auth_client, "未登录删除测试")["edition"]["id"]
    # 确认词错误
    r = _delete(auth_client, edition_id, "确认")
    assert r.status_code == 422 and r.json()["code"] == "DELETE_CONFIRM_REQUIRED"
    # 缺 confirm 字段
    r = _delete(auth_client, edition_id, "")
    assert r.status_code == 422
    # 确认词前后空格可接受
    r = _delete(auth_client, edition_id, " 删除 ")
    assert r.status_code == 200
    # 404
    r = _delete(auth_client, 999999)
    assert r.status_code == 404
    # 未登录 401
    r = client.post("/api/auth/logout", headers=CSRF)
    assert r.status_code == 200
    r = _delete(client, edition2)
    assert r.status_code == 401
    # 恢复登录后缺少 CSRF 头 -> 403
    assert login(client).status_code == 200
    r = client.request("DELETE", f"/api/editions/{edition2}", json={"confirm": "删除"})
    assert r.status_code == 403 and r.json()["code"] == "CSRF_FAILED"
    # 带 CSRF 可正常删除
    r = _delete(client, edition2)
    assert r.status_code == 200, r.text


def test_delete_blocked_by_p0_frozen_sample(auth_client, db):
    c = auth_client
    ed = _manual(c, "P0 冻结保护测试书")
    edition_id = ed["edition"]["id"]
    batch = P0Batch(name="P0 删除保护测试", status="completed")
    db.add(batch)
    db.flush()
    sample = P0Sample(batch_id=batch.id, sample_type="shelf_A01", isbn13="9780000000123", edition_id=edition_id)
    db.add(sample)
    db.commit()
    sample_id = sample.id

    detail = c.get(f"/api/editions/{edition_id}").json()
    assert detail["can_delete"] is False
    assert "P0/A01" in detail["delete_block_reason"]
    r = _delete(c, edition_id, "删除")
    assert r.status_code == 409 and r.json()["code"] == "P0_FROZEN"
    with SessionLocal() as s:
        assert s.get(Edition, edition_id) is not None
        assert s.scalar(select(P0Sample).where(P0Sample.edition_id == edition_id)) is not None
    # 解除 P0 关联后可删除（批次样本本身仍保留）
    with SessionLocal() as s:
        smp = s.get(P0Sample, sample_id)
        smp.edition_id = None
        s.commit()
    detail = c.get(f"/api/editions/{edition_id}").json()
    assert detail["can_delete"] is True
    r = _delete(c, edition_id, "删除")
    assert r.status_code == 200, r.text
    with SessionLocal() as s:
        assert s.get(P0Sample, sample_id) is not None


def test_delete_blocked_while_lookup_running(auth_client, db):
    c = auth_client
    edition_id = _manual(c, "查询中删除保护测试书")["edition"]["id"]
    job = Job(
        type="lookup",
        status="running",
        target_type="edition",
        target_id=edition_id,
        payload_json={},
        attempts=1,
        max_attempts=3,
        run_after=utcnow(),
    )
    db.add(job)
    db.commit()
    detail = c.get(f"/api/editions/{edition_id}").json()
    assert detail["can_delete"] is False
    assert "查询" in detail["delete_block_reason"]
    r = _delete(c, edition_id, "删除")
    assert r.status_code == 409 and r.json()["code"] == "DELETE_ACTIVE_JOB"
    with SessionLocal() as s:
        j = s.get(Job, job.id)
        j.status = "succeeded"
        s.commit()
    detail = c.get(f"/api/editions/{edition_id}").json()
    assert detail["can_delete"] is True
    r = _delete(c, edition_id, "删除")
    assert r.status_code == 200, r.text


def test_delete_post_alias_for_mobile_webviews(auth_client):
    """部分手机 WebView/隧道代理拒绝带 body 的 DELETE；POST /editions/{id}/delete 等价可用。"""
    c = auth_client
    edition_id = _manual(c, "POST 别名删除测试")["edition"]["id"]
    r = c.post(f"/api/editions/{edition_id}/delete", json={"confirm": "不删"}, headers=CSRF)
    assert r.status_code == 422 and r.json()["code"] == "DELETE_CONFIRM_REQUIRED"
    r = c.post(f"/api/editions/{edition_id}/delete", json={"confirm": "删除"}, headers=CSRF)
    assert r.status_code == 200, r.text
    assert r.json()["deleted"]["title"] == "POST 别名删除测试"
    assert c.get(f"/api/editions/{edition_id}").status_code == 404
    gh = c.get("/api/history", params={"action": "delete"}).json()["items"]
    assert any(x["action"] == "edition.delete" and x["edition_title"] == "POST 别名删除测试" for x in gh)


def test_delete_max_id_reuse_keeps_history_separate(auth_client, db):
    """删除最大 ID 后 SQLite 会复用 ID；新书历史不得混入旧书审计，全局历史仍显示旧书名。"""
    c = auth_client
    old = _manual(c, "旧书-将被删除")["edition"]["id"]
    assert old == db.scalar(select(func.max(Edition.id)))
    r = _delete(c, old, "删除")
    assert r.status_code == 200, r.text
    new = _manual(c, "新书-复用 ID")["edition"]["id"]
    assert new == old, "预期 SQLite 复用被删除的最大 editions.id"
    new_detail = c.get(f"/api/editions/{new}").json()
    assert new_detail["title"] == "新书-复用 ID"

    new_hist = c.get(f"/api/editions/{new}/history").json()["items"]
    assert [x["action"] for x in new_hist] == ["edition.manual_create"], [x["action"] for x in new_hist]
    assert all(x["summary"].find("旧书-将被删除") < 0 for x in new_hist)

    gh = c.get("/api/history", params={"limit": 100}).json()["items"]
    delete_item = next(x for x in gh if x["action"] == "edition.delete")
    assert delete_item["edition_id"] is None and delete_item["edition_title"] == "旧书-将被删除"
    old_create = next(x for x in gh if x["action"] == "edition.manual_create" and x["edition_title"] == "旧书-将被删除")
    assert old_create["edition_id"] is None
    new_create = next(x for x in gh if x["action"] == "edition.manual_create" and x["edition_title"] == "新书-复用 ID")
    assert new_create["edition_id"] == new
    # 旧书删除后的 ID 复用时，旧审计不进入新书历史；新书删除/编辑能正常记录
    r = c.patch(f"/api/editions/{new}", json={"title": "新书-改名"}, headers=CSRF)
    assert r.status_code == 200, r.text
    new_hist2 = c.get(f"/api/editions/{new}/history").json()["items"]
    assert [x["action"] for x in new_hist2] == ["edition.edit", "edition.manual_create"]
    assert all(x["summary"].find("旧书-将被删除") < 0 for x in new_hist2)
