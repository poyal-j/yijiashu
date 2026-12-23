"""分册独立书目（方案 B）：新增分册、拆分复本、套装分组、独立编辑/电子书、保护与历史。"""
from __future__ import annotations

import io
import uuid

from PIL import Image
from sqlalchemy import func, select

from app.config import get_settings
from app.db import SessionLocal, utcnow
from app.models import (
    BookSet,
    Copy,
    EbookFile,
    Edition,
    Job,
    P0Batch,
    P0Sample,
    User,
)
from tests.conftest import CSRF, login

SHELF = "A05"
ISBN = "9780000000555"


def _lin(db) -> User:
    return db.scalar(select(User).where(User.username == "lin"))


def _jpeg_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (240, 360), (50, 110, 90)).save(buf, format="JPEG")
    return buf.getvalue()


def _manual(client, title: str, shelf: str = SHELF, **extra):
    body = {
        "title": title,
        "authors": [{"name": "分册作者", "role": "作者"}],
        "publisher": "分册出版社",
        "publish_date": "2024-05",
        "edition_statement": "第1版",
        "shelf_level_code": shelf,
        "tags": ["分册测试"],
    }
    body.update(extra)
    r = client.post("/api/editions/manual", json=body, headers=CSRF)
    assert r.status_code == 200, r.text
    return r.json()


def _source_with_isbn(client, title="分册测试套书", isbn=ISBN) -> tuple[int, int]:
    """创建带真实 ISBN 的源书目（manual 不能填 ISBN，测试里补写 DB），返回 (edition_id, copy_id)。"""
    data = _manual(client, title)
    eid = data["edition"]["id"]
    with SessionLocal() as s:
        ed = s.get(Edition, eid)
        ed.isbn13 = isbn
        ed.isbn10 = None
        ed.raw_isbn = isbn
        s.commit()
    return eid, data["copy"]["id"]


def _add_copy(client, edition_id: int, shelf: str = SHELF) -> int:
    r = client.post(
        f"/api/editions/{edition_id}/copies",
        json={"client_uuid": f"vtest-{uuid.uuid4().hex}", "shelf_level_code": shelf},
        headers=CSRF,
    )
    assert r.status_code == 200, r.text
    return r.json()["copy"]["id"]


def _add_cover(client, edition_id: int):
    r = client.post(
        f"/api/editions/{edition_id}/cover",
        files={"file": ("cover.jpg", _jpeg_bytes(), "image/jpeg")},
        headers=CSRF,
    )
    assert r.status_code == 200, r.text
    return r.json()["edition"]


def _add_ebook(client, edition_id: int, name="分册测试.pdf"):
    r = client.post(
        f"/api/editions/{edition_id}/ebooks",
        files={"file": (name, b"%PDF-1.4\n% volume test\n%%EOF\n", "application/pdf")},
        headers=CSRF,
    )
    assert r.status_code == 200, r.text
    return r.json()["ebook"]


def _create_volume(client, source_id: int, label="下册", index=2, total=2, shelf=SHELF):
    body = {"volume_label": label, "shelf_level_code": shelf}
    if index is not None:
        body["volume_index"] = index
    if total is not None:
        body["volume_total"] = total
    return client.post(f"/api/editions/{source_id}/volumes", json=body, headers=CSRF)


def _split(client, copy_id: int, label="下册", index=2, total=2, **src):
    body = {"volume_label": label}
    if index is not None:
        body["volume_index"] = index
    if total is not None:
        body["volume_total"] = total
    body.update(src)
    return client.post(f"/api/copies/{copy_id}/split", json=body, headers=CSRF)


# ---------------------------------------------------------------------------
# 新增分册
# ---------------------------------------------------------------------------
def test_create_volume_same_isbn_set_clone_and_independent(auth_client, db):
    c = auth_client
    source_id, source_copy = _source_with_isbn(c)
    _add_cover(c, source_id)
    _add_ebook(c, source_id)

    r = _create_volume(c, source_id, label="下册", index=2, total=2)
    assert r.status_code == 200, r.text
    data = r.json()
    new = data["edition"]
    source = data["source_edition"]
    copy = data["copy"]
    new_id = new["id"]
    assert new_id != source_id
    assert new["isbn13"] == ISBN and source["isbn13"] == ISBN
    assert new["volume_label"] == "下册" and new["volume_index"] == 2 and new["volume_total"] == 2
    assert new["title"] == "分册测试套书"
    assert new["publisher"] == "分册出版社" and new["authors"][0]["name"] == "分册作者"
    assert "分册测试" in new["tags"]
    assert source["set_id"] is not None and source["set_id"] == new["set_id"]
    assert source["volume_total"] == 2
    with SessionLocal() as s:
        bs = s.get(BookSet, new["set_id"])
        assert bs is not None and bs.name == "分册测试套书" and bs.total_volumes == 2
        assert s.scalar(select(func.count(Edition.id)).where(Edition.set_id == bs.id)) == 2
    # 实体册追加到目标层末尾，带分册标签
    assert copy["edition_id"] == new_id and copy["volume_label"] == "下册"
    assert copy["shelf_level_code"] == SHELF and copy["shelf_order"] == 2
    level = c.get(f"/api/shelves/levels/{SHELF}").json()
    assert [b["edition_id"] for b in level["books"]] == [source_id, new_id]
    # 封面复制为独立文件；电子书不继承
    assert new["cover_url"] and source["cover_url"] and new["cover_url"] != source["cover_url"]
    assert new["ebooks"] == [] and new["ebook_status"] == "missing"
    assert len(source["ebooks"]) == 1 and source["ebook_status"] == "have"
    with SessionLocal() as s:
        files = {p.name for p in get_settings().covers_path.glob(f"cover_{new_id}_*.jpg")}
        assert files
        # 无查询任务、无查询结果
        assert s.scalars(select(Job).where(Job.target_id == new_id, Job.target_type == "edition")).all() == []
        assert s.get(Edition, new_id).lookup_results == []
    # 套装分册 & 详情字段
    assert len(new["set_volumes"]) == 2 and new["set_total_volumes"] == 2
    # 有分册序号的排前；未填序号的源书目排在后面
    assert [v["volume_label"] for v in new["set_volumes"]] == ["下册", None]
    assert new["can_volume_create"] is True and new["can_split"] is False
    assert "只有 1 册" in new["split_block_reason"]
    # 独立编辑：改新分册不影响源；改源不影响新分册
    r = c.patch(f"/api/editions/{new_id}", json={"title": "分册测试套书（下册）"}, headers=CSRF)
    assert r.status_code == 200, r.text
    assert c.get(f"/api/editions/{source_id}").json()["title"] == "分册测试套书"
    r = c.patch(f"/api/editions/{source_id}", json={"subtitle": "上册专用副标题"}, headers=CSRF)
    assert r.status_code == 200, r.text
    got_new = c.get(f"/api/editions/{new_id}").json()
    assert got_new["title"] == "分册测试套书（下册）" and got_new["subtitle"] is None
    # 新分册可独立上传电子书，源不变
    _add_ebook(c, new_id, "下册.pdf")
    assert len(c.get(f"/api/editions/{new_id}").json()["ebooks"]) == 1
    assert len(c.get(f"/api/editions/{source_id}").json()["ebooks"]) == 1
    # 列表项带套装/分册字段
    items = {i["id"]: i for i in c.get("/api/editions", params={"page_size": 100}).json()["items"]}
    assert items[new_id]["volume_label"] == "下册" and items[new_id]["set_name"] == "分册测试套书"
    # 历史：源与新分册都包含新增分册；全局 volume 类别可筛
    for eid in (source_id, new_id):
        h = c.get(f"/api/editions/{eid}/history").json()["items"]
        assert any(x["action"] == "edition.volume_create" for x in h), [x["action"] for x in h]
    gh = c.get("/api/history", params={"action": "volume"}).json()["items"]
    hit = next(x for x in gh if x["action"] == "edition.volume_create" and x["entity_id"] == new_id)
    assert hit["action_label"] == "新增分册书目"
    assert "分册测试套书" in hit["summary"] and "下册" in hit["summary"] and "2/2" in hit["summary"]
    assert hit["edition_id"] == new_id
    # 删除新分册不影响源封面（独立封面文件）
    r = c.request("DELETE", f"/api/editions/{new_id}", json={"confirm": "删除"}, headers=CSRF)
    assert r.status_code == 200, r.text
    source_after = c.get(f"/api/editions/{source_id}").json()
    assert source_after["cover_url"] and source_after["ebooks"][0]
    with SessionLocal() as s:
        assert s.get(Edition, source_id) is not None and s.get(Edition, new_id) is None
    assert not list(get_settings().covers_path.glob(f"cover_{new_id}_*.jpg"))


def test_create_volume_existing_set_and_validation(auth_client, db):
    c = auth_client
    source_id, _ = _source_with_isbn(c, title="同套书目")
    other = _manual(c, "同套另一册")["edition"]["id"]
    # 两本书建立同一套装
    assert c.patch(f"/api/editions/{source_id}", json={"set_name": "测试系列"}, headers=CSRF).status_code == 200
    assert c.patch(f"/api/editions/{other}", json={"set_name": "测试系列"}, headers=CSRF).status_code == 200
    with SessionLocal() as s:
        set_id = s.get(Edition, source_id).set_id
        assert s.get(Edition, other).set_id == set_id
        before_sets = int(s.scalar(select(func.count(BookSet.id))) or 0)

    r = _create_volume(c, source_id, label="上册", index=1, total=3)
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["edition"]["set_id"] == set_id
    assert data["source_edition"]["set_id"] == set_id and data["source_edition"]["volume_total"] == 3
    with SessionLocal() as s:
        assert int(s.scalar(select(func.count(BookSet.id))) or 0) == before_sets
        assert s.get(BookSet, set_id).total_volumes == 3
    # 校验
    assert c.post(f"/api/editions/{source_id}/volumes", json={"volume_label": "", "shelf_level_code": SHELF}, headers=CSRF).status_code == 422
    assert c.post(f"/api/editions/{source_id}/volumes", json={"volume_label": "下册", "shelf_level_code": "Z99"}, headers=CSRF).status_code == 422
    r = c.post(f"/api/editions/{source_id}/volumes", json={"volume_label": "下册", "volume_index": 4, "volume_total": 3, "shelf_level_code": SHELF}, headers=CSRF)
    assert r.status_code == 422 and r.json()["code"] == "VALIDATION_ERROR"
    assert c.post("/api/editions/999999/volumes", json={"volume_label": "下册", "shelf_level_code": SHELF}, headers=CSRF).status_code == 404
    assert c.post(f"/api/editions/{source_id}/volumes", json={"volume_label": "下册", "shelf_level_code": SHELF}).status_code == 403


# ---------------------------------------------------------------------------
# 拆分复本
# ---------------------------------------------------------------------------
def test_split_copy_keeps_status_location_and_creates_independent_volume(auth_client, db):
    c = auth_client
    source_id, copy1 = _source_with_isbn(c, title="中国医院建设指南测试")
    copy2 = _add_copy(c, source_id)  # A05 第 2 册
    _add_cover(c, source_id)
    _add_ebook(c, source_id)
    before = c.get(f"/api/editions/{source_id}").json()
    assert before["copy_count"] == 2 and before["can_split"] is True

    r = _split(
        c, copy2, label="中册", index=2, total=3,
        source_volume_label="上册", source_volume_index=1, source_volume_total=3,
    )
    assert r.status_code == 200, r.text
    data = r.json()
    new = data["edition"]
    source = data["source_edition"]
    copy = data["copy"]
    new_id = new["id"]
    assert new_id != source_id and new["isbn13"] == ISBN
    assert new["volume_label"] == "中册" and new["volume_index"] == 2 and new["volume_total"] == 3
    # 源书目：保留 1 册、分册字段更新、仍持有电子书
    assert source["copy_count"] == 1 and [x["id"] for x in source["copies"]] == [copy1]
    assert source["volume_label"] == "上册" and source["volume_index"] == 1 and source["volume_total"] == 3
    assert source["ebooks"] and source["ebook_status"] == "have"
    # 新分册：同套装、1 册（原 copy id/状态/架位/顺序不变）、分册标签、独立封面、无电子书
    assert new["set_id"] == source["set_id"] and new["set_id"] is not None
    assert copy["id"] == copy2 and copy["edition_id"] == new_id and copy["volume_label"] == "中册"
    assert copy["status"] == "on_shelf" and copy["shelf_level_code"] == SHELF and copy["shelf_order"] == 2
    assert new["copy_count"] == 1 and new["copies"][0]["id"] == copy2
    assert new["cover_url"] and new["cover_url"] != source["cover_url"]
    assert new["ebooks"] == [] and new["ebook_status"] == "missing"
    # 层内顺序不变：源 copy1 第1、新分册 copy2 第2
    level = c.get(f"/api/shelves/levels/{SHELF}").json()
    assert [(b["copy_id"], b["edition_id"], b["shelf_order"]) for b in level["books"]] == [
        (copy1, source_id, 1),
        (copy2, new_id, 2),
    ]
    # 套装与同套分册
    with SessionLocal() as s:
        assert s.get(Edition, new_id).set_id == s.get(Edition, source_id).set_id
        assert s.get(Copy, copy2).edition_id == new_id
        assert s.get(Edition, new_id).ebooks == []
        set_row = s.get(BookSet, source["set_id"])
        assert set_row is not None and set_row.name == "中国医院建设指南测试" and set_row.total_volumes == 3
    assert len(new["set_volumes"]) == 2
    assert [v["volume_label"] for v in new["set_volumes"]] == ["上册", "中册"]
    # 独立编辑
    c.patch(f"/api/editions/{new_id}", json={"title": "中国医院建设指南（中册）"}, headers=CSRF)
    c.patch(f"/api/editions/{source_id}", json={"title": "中国医院建设指南（上册）"}, headers=CSRF)
    assert c.get(f"/api/editions/{new_id}").json()["title"] == "中国医院建设指南（中册）"
    assert c.get(f"/api/editions/{source_id}").json()["title"] == "中国医院建设指南（上册）"
    # 历史：源/新都记录拆分；全局 volume 类别与摘要
    for eid in (source_id, new_id):
        h = c.get(f"/api/editions/{eid}/history").json()["items"]
        assert any(x["action"] == "edition.split_volume" for x in h), [x["action"] for x in h]
    gh = c.get("/api/history", params={"action": "volume"}).json()["items"]
    hit = next(x for x in gh if x["action"] == "edition.split_volume" and x["entity_id"] == new_id)
    assert hit["action_label"] == "拆分复本为分册" and "拆分复本" in hit["summary"]
    assert "中册" in hit["summary"] and "中国医院建设指南测试" in hit["summary"]
    # 同套再补第三册（新增分册）→ set 内 3 册，序号排序
    r = _create_volume(c, source_id, label="下册", index=3, total=3)
    assert r.status_code == 200, r.text
    third = r.json()["edition"]
    assert third["set_id"] == source["set_id"]
    vols = c.get(f"/api/editions/{source_id}").json()["set_volumes"]
    assert [v["volume_label"] for v in vols] == ["上册", "中册", "下册"]
    assert [v["is_current"] for v in vols] == [True, False, False]


def test_split_sold_copy_and_last_copy_guard(auth_client, db):
    c = auth_client
    source_id, copy1 = _source_with_isbn(c, title="已卖出复本拆分测试")
    copy2 = _add_copy(c, source_id)
    r = c.post(f"/api/copies/{copy2}/sell", json={"note": "拆前已卖"}, headers=CSRF)
    assert r.status_code == 200, r.text
    r = _split(c, copy2, label="下册", index=2, total=2, source_volume_label="上册", source_volume_index=1, source_volume_total=2)
    assert r.status_code == 200, r.text
    data = r.json()
    copy = data["copy"]
    assert copy["status"] == "sold" and copy["shelf_level_code"] is None
    assert copy["last_location_code"] == SHELF and copy["sold_note"] == "拆前已卖"
    assert data["edition"]["copy_count"] == 1 and data["source_edition"]["copy_count"] == 1
    assert data["edition"]["sold_count"] == 1 and data["source_edition"]["on_shelf_count"] == 1
    # 源书目只剩 1 册：再拆应拒绝
    r = _split(c, copy1, label="中册", index=2, total=3)
    assert r.status_code == 409 and r.json()["code"] == "SPLIT_LAST_COPY"
    # 新增分册不受“只剩一册”限制
    r = _create_volume(c, source_id, label="下册", index=3, total=3)
    assert r.status_code == 200, r.text


def test_split_can_clear_source_volume_fields(auth_client, db):
    c = auth_client
    source_id, _ = _source_with_isbn(c, title="清空源分册字段测试")
    copy2 = _add_copy(c, source_id)
    # 先给源书目填上分册字段
    r = c.patch(f"/api/editions/{source_id}", json={"volume_label": "上册", "volume_index": 1, "volume_total": 2}, headers=CSRF)
    assert r.status_code == 200, r.text
    r = _split(
        c, copy2, label="第2册", index=None, total=None,
        source_volume_label=None, source_volume_index=None, source_volume_total=None,
    )
    assert r.status_code == 200, r.text
    data = r.json()
    src = data["source_edition"]
    new = data["edition"]
    # 显式 null 清空源字段；新分册未填总数时不回填旧值
    assert src["volume_label"] is None and src["volume_index"] is None and src["volume_total"] is None
    assert new["volume_label"] == "第2册" and new["volume_index"] is None and new["volume_total"] is None
    # 新分册给总数但源显式清空：源保持空，新有总数
    copy3 = _add_copy(c, source_id)
    r = _split(
        c, copy3, label="第3册", index=3, total=3,
        source_volume_label=None, source_volume_index=None, source_volume_total=None,
    )
    assert r.status_code == 200, r.text
    src = r.json()["source_edition"]
    new2 = r.json()["edition"]
    assert src["volume_label"] is None and src["volume_index"] is None and src["volume_total"] is None
    assert new2["volume_label"] == "第3册" and new2["volume_index"] == 3 and new2["volume_total"] == 3


def test_volume_create_and_split_guards(auth_client, db):
    c = auth_client
    source_id, copy1 = _source_with_isbn(c, title="分册保护测试")
    copy2 = _add_copy(c, source_id)
    # P0 冻结保护
    batch = P0Batch(name="分册 P0 保护", status="completed")
    db.add(batch)
    db.flush()
    sample = P0Sample(batch_id=batch.id, sample_type="shelf_A01", isbn13="9780000000999", edition_id=source_id)
    db.add(sample)
    db.commit()
    detail = c.get(f"/api/editions/{source_id}").json()
    assert detail["can_volume_create"] is False and "P0/A01" in detail["volume_create_block_reason"]
    assert detail["can_split"] is False and "P0/A01" in detail["split_block_reason"]
    r = _create_volume(c, source_id, label="下册")
    assert r.status_code == 409 and r.json()["code"] == "P0_FROZEN"
    r = _split(c, copy2, label="下册")
    assert r.status_code == 409 and r.json()["code"] == "P0_FROZEN"
    # 解除 P0 后加进行中任务 → ACTIVE_JOB
    with SessionLocal() as s:
        smp = s.get(P0Sample, sample.id)
        smp.edition_id = None
        s.commit()
    job = Job(
        type="lookup", status="running", target_type="edition", target_id=source_id,
        payload_json={}, attempts=1, max_attempts=3, run_after=utcnow(),
    )
    db.add(job)
    db.commit()
    detail = c.get(f"/api/editions/{source_id}").json()
    assert detail["can_volume_create"] is False and "查询" in detail["volume_create_block_reason"]
    r = _create_volume(c, source_id, label="下册")
    assert r.status_code == 409 and r.json()["code"] == "ACTIVE_JOB"
    r = _split(c, copy2, label="下册")
    assert r.status_code == 409 and r.json()["code"] == "ACTIVE_JOB"
    with SessionLocal() as s:
        s.get(Job, job.id).status = "succeeded"
        s.commit()
    # 校验/权限
    assert _split(c, 999999, label="下册").status_code == 404
    assert _split(c, copy2, label="").status_code == 422
    assert c.post(f"/api/editions/{source_id}/volumes", json={"volume_label": "下册", "shelf_level_code": SHELF}).status_code == 403
    # 未登录 401
    assert c.post("/api/auth/logout", headers=CSRF).status_code == 200
    assert c.post(f"/api/editions/{source_id}/volumes", json={"volume_label": "下册", "shelf_level_code": SHELF}, headers=CSRF).status_code == 401
    assert c.post(f"/api/copies/{copy2}/split", json={"volume_label": "下册"}, headers=CSRF).status_code == 401
    assert login(c).status_code == 200
    # 正常拆分成功
    r = _split(c, copy2, label="下册", index=2, total=2)
    assert r.status_code == 200, r.text
