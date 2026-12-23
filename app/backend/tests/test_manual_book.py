"""无 ISBN 图书手动入库：不伪造 ISBN、不联网查询、追加到架层、可手动封面/编辑。"""
from __future__ import annotations

import uuid

from sqlalchemy import select

from app.db import SessionLocal
from app.models import Copy, Edition, Job
from tests.conftest import CSRF
from tests.test_manual_cover import _jpeg


def _payload(**overrides):
    base = {
        "title": "无 ISBN 的老书",
        "subtitle": "内部资料",
        "edition_statement": "第1版",
        "authors": [{"name": "张三", "role": "主编"}, {"name": "李四", "role": None}],
        "publisher": "内部出版社",
        "publish_date": "1998-05",
        "binding": "平装",
        "pages": "204",
        "price": "12.50",
        "description": "一本没有 ISBN 的书。",
        "category_l1": "医院管理",
        "category_l2": "医院运营",
        "tags": ["内部资料", "老书"],
        "toc": [{"level": 1, "title": "第一章"}, {"level": 2, "title": "第一节"}],
        "shelf_level_code": "A03",
        "client_uuid": str(uuid.uuid4()),
    }
    base.update(overrides)
    return base


def test_create_manual_book_without_isbn(auth_client, db):
    c = auth_client
    r = c.post("/api/editions/manual", json=_payload(), headers=CSRF)
    assert r.status_code == 200, r.text
    data = r.json()
    ed = data["edition"]
    assert data["duplicate"] is False
    assert ed["isbn13"] is None and ed["isbn10"] is None and ed["raw_isbn"] is None
    assert ed["title"] == "无 ISBN 的老书"
    assert ed["info_status"] == "complete"
    assert ed["manual_fields"]
    assert {"title", "authors", "publisher", "publish_date", "edition_statement", "tags", "toc"} <= set(ed["manual_fields"])
    assert ed["cover_url"] is None
    assert ed["p0_sample_ids"] == []
    copy = data["copy"]
    assert copy["shelf_level_code"] == "A03" and copy["shelf_order"] == 1
    assert copy["status"] == "on_shelf"

    # 不创建联网查询任务
    with db.begin():
        jobs = db.scalars(select(Job).where(Job.target_id == ed["id"], Job.target_type == "edition")).all()
        assert jobs == []
        db_ed = db.get(Edition, ed["id"])
        assert db_ed.isbn13 is None

    # 书库列表/搜索可见；ISBN 为 null 不影响标题搜索
    listed = c.get("/api/editions", params={"q": "无 ISBN"}).json()
    found = next(item for item in listed["items"] if item["id"] == ed["id"])
    assert found["isbn13"] is None
    assert found["location"] == "A03"

    # 无 ISBN 图书不支持联网查询
    r = c.post(f"/api/editions/{ed['id']}/refresh", headers=CSRF)
    assert r.status_code == 422
    assert r.json()["code"] == "NO_ISBN"

    # 手动封面仍可用
    r = c.post(
        f"/api/editions/{ed['id']}/cover",
        files={"file": ("cover.jpg", _jpeg(600, 900), "image/jpeg")},
        headers=CSRF,
    )
    assert r.status_code == 200, r.text
    assert "manual=1" in r.json()["edition"]["cover_url"]


def test_partial_manual_book_is_pending_and_still_on_shelf(auth_client):
    r = auth_client.post(
        "/api/editions/manual",
        json={"title": "只有书名的无 ISBN 书", "shelf_level_code": "A03"},
        headers=CSRF,
    )
    assert r.status_code == 200, r.text
    ed = r.json()["edition"]
    assert ed["isbn13"] is None
    assert ed["info_status"] == "pending_info"
    assert "authors" in ed["missing_fields"] and "publisher" in ed["missing_fields"]
    assert r.json()["copy"]["shelf_order"] == 1


def test_manual_books_append_order_and_client_uuid_idempotent(auth_client):
    r1 = auth_client.post("/api/editions/manual", json=_payload(title="第一本"), headers=CSRF)
    payload2 = _payload(title="第二本", shelf_level_code="A03")
    r2 = auth_client.post("/api/editions/manual", json=payload2, headers=CSRF)
    assert r1.status_code == 200 and r2.status_code == 200
    assert r1.json()["copy"]["shelf_order"] == 1
    assert r2.json()["copy"]["shelf_order"] == 2

    # 同一 client_uuid 重试不重复创建
    r3 = auth_client.post("/api/editions/manual", json=payload2, headers=CSRF)
    assert r3.status_code == 200, r3.text
    assert r3.json()["duplicate"] is True
    assert r3.json()["copy"]["id"] == r2.json()["copy"]["id"]
    assert r3.json()["edition"]["id"] == r2.json()["edition"]["id"]
    assert auth_client.get("/api/editions", params={"q": "第二本"}).json()["total"] == 1


def test_manual_book_without_shelf_is_saved_as_uncollected(auth_client):
    """未选层位 = 保存为未收藏书目（无在架实体册），可在书库“未收藏”筛选中验证。"""
    r = auth_client.post(
        "/api/editions/manual",
        json={"title": "暂不入架的无 ISBN 书", "shelf_level_code": "", "authors": [{"name": "王五", "role": None}]},
        headers=CSRF,
    )
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["copy"] is None
    ed = data["edition"]
    assert ed["isbn13"] is None
    assert ed["copy_count"] == 0
    assert ed["status_summary"] == "uncollected"
    listed = auth_client.get("/api/editions", params={"filter": "uncollected"}).json()
    assert any(item["id"] == ed["id"] for item in listed["items"])
    # 不占任何架位、不创建查询任务
    with SessionLocal() as s:
        jobs = s.scalars(select(Job).where(Job.target_id == ed["id"], Job.target_type == "edition")).all()
        assert jobs == []
        assert s.scalars(select(Copy).where(Copy.edition_id == ed["id"])).all() == []
    assert auth_client.get("/api/shelves").status_code == 200


def test_manual_book_validation_and_auth(client, auth_client):
    c = auth_client
    r = c.post("/api/editions/manual", json=_payload(title="   "), headers=CSRF)
    assert r.status_code == 422
    r = c.post("/api/editions/manual", json=_payload(shelf_level_code="Z99"), headers=CSRF)
    assert r.status_code == 422

    r = c.post("/api/auth/logout", headers=CSRF)
    assert r.status_code == 200
    r = client.post("/api/editions/manual", json=_payload(), headers=CSRF)
    assert r.status_code == 401
