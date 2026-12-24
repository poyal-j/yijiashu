"""V1.2 书架拍照整理：锁定、识别（假 AI）、校对、缺失、应用、撤销、跨架迁移。"""
from __future__ import annotations

import json
from io import BytesIO

import pytest
from PIL import Image
from sqlalchemy import select

from app.constants import COPY_ON_SHELF, COPY_PENDING_LOCATION, INFO_PENDING
from app.db import SessionLocal
from app.models import AuditLog, Copy, Edition, RearrangeMissing, RearrangeSlot, RearrangeTask
from app.services import rearrange_ai
from tests.conftest import CSRF


def _jpg() -> bytes:
    buf = BytesIO()
    Image.new("RGB", (900, 500), (225, 232, 225)).save(buf, format="JPEG")
    return buf.getvalue()


def _seed_books(db):
    """在 A01/B01 各放几本用于整理的简单书。"""
    def add(title: str, isbn: str):
        ed = Edition(title=title, isbn13=isbn, raw_isbn=isbn, info_status=INFO_PENDING, language="zh-CN")
        db.add(ed)
        db.flush()
        return ed

    e1 = add("整理测试甲", "9780000000001")
    e2 = add("整理测试乙", "9780000000002")
    e3 = add("整理测试丙", "9780000000003")
    copies = {
        "甲": Copy(edition_id=e1.id, status=COPY_ON_SHELF, shelf_level_code="A01", shelf_order=1),
        "乙": Copy(edition_id=e2.id, status=COPY_ON_SHELF, shelf_level_code="A01", shelf_order=2),
        "丙": Copy(edition_id=e3.id, status=COPY_ON_SHELF, shelf_level_code="B01", shelf_order=1),
    }
    for c in copies.values():
        db.add(c)
    db.commit()
    return e1, e2, e3, copies


@pytest.fixture()
def fake_ai(monkeypatch):
    """按层位返回预设识别结果；可 push 队列覆盖（多张照片时按调用顺序）。"""
    state: dict = {"by_level": {}, "queue": []}

    def fake(db, image_bytes, level_code, candidates, *, part=None):  # noqa: ARG001
        if state["queue"]:
            books = state["queue"].pop(0)
        else:
            books = state["by_level"].get(level_code, [])
        normalized = []
        for i, b in enumerate(books, start=1):
            normalized.append(
                {
                    "position": i,
                    "spine_text": b.get("spine_text") or "",
                    "candidate_id": b.get("candidate_id"),
                    "confidence": b.get("confidence") or ("high" if b.get("candidate_id") else "low"),
                    "is_thin": bool(b.get("is_thin")),
                    "unknown_reason": b.get("unknown_reason") or ("" if b.get("candidate_id") else "测试未知"),
                    "bbox": b.get("bbox") or [i * 10, 100, i * 10 + 9, 900],
                }
            )
        return {
            "books": normalized,
            "observed_count": len(normalized),
            "notes": "fake",
            "usage": {"prompt_tokens": 1000, "completion_tokens": 500, "total_tokens": 1500},
            "cost_cny": 0.003,
            "model": "fake-vision",
            "prompt_version": "test",
            "raw": {"fake": True},
        }

    monkeypatch.setattr(rearrange_ai, "recognize", fake)
    return state


def _upload_photo(client, task_id: int, level: str, data: bytes | None = None):
    return client.post(
        f"/api/rearrange/tasks/{task_id}/photos",
        data={"target_level_code": level, "crop": json.dumps({"x1": 0.02, "y1": 0.1, "x2": 0.98, "y2": 0.9})},
        files={"file": ("level.jpg", data or _jpg(), "image/jpeg")},
        headers=CSRF,
    )


def test_rearrange_cross_shelf_apply_lock_and_undo(auth_client, db, fake_ai):
    e1, e2, e3, copies = _seed_books(db)
    c = auth_client

    # 1) 建任务（局部范围 A01+B01）→ 锁定
    r = c.post("/api/rearrange/tasks", json={"scope_type": "levels", "scope": {"levels": ["A01", "B01"]}}, headers=CSRF)
    assert r.status_code == 200, r.text
    task = r.json()
    task_id = task["id"]
    assert task["expected_count"] == 3
    assert task["status"] == "draft"
    assert task["is_active"] is True and task["can_apply"] is False

    # 锁定期间：馆藏写操作被拒绝
    locked = c.post("/api/copies/{}/move".format(copies["甲"].id), json={"shelf_level_code": "A02"}, headers=CSRF)
    assert locked.status_code == 409, locked.text
    assert locked.json()["code"] == "REARRANGE_LOCKED"
    locked_scan = c.post("/api/scan/sessions", json={"mode": "continuous", "target_level_code": "A01", "device_id": "pytest"}, headers=CSRF)
    assert locked_scan.status_code == 409
    # 读接口仍可用
    assert c.get("/api/shelves").status_code == 200

    # 2) 拍照 + 假识别：新布局 A01=[丙(原B01), 乙(原A01)]，B01=[甲(原A01)]
    fake_ai["by_level"] = {
        "A01": [
            {"candidate_id": e3.id, "spine_text": "整理测试丙"},
            {"candidate_id": e2.id, "spine_text": "整理测试乙"},
        ],
        "B01": [{"candidate_id": e1.id, "spine_text": "整理测试甲"}],
    }
    p1 = _upload_photo(c, task_id, "A01")
    assert p1.status_code == 200, p1.text
    task = p1.json()
    photo_a = next(p for p in task["photos"] if p["target_level_code"] == "A01")
    assert photo_a["cropped"] is True and photo_a["status"] == "pending"
    r = c.post(f"/api/rearrange/tasks/{task_id}/photos/{photo_a['id']}/recognize", headers=CSRF)
    assert r.status_code == 200, r.text
    task = r.json()
    assert task["unresolved_slot_count"] == 0
    assert task["missing_count"] == 1  # A01 的甲尚未出现于 B01 照片

    p2 = _upload_photo(c, task_id, "B01")
    assert p2.status_code == 200, p2.text
    photo_b = next(p for p in p2.json()["photos"] if p["target_level_code"] == "B01")
    r = c.post(f"/api/rearrange/tasks/{task_id}/photos/{photo_b['id']}/recognize", headers=CSRF)
    assert r.status_code == 200, r.text
    task = r.json()
    assert task["slot_count"] == 3 and task["missing_count"] == 0
    assert task["can_apply"] is True, task["blockers"]
    assert task["status"] == "ready"

    # 3) 应用：跨架迁移
    r = c.post(f"/api/rearrange/tasks/{task_id}/apply", json={"update_level_photos": True}, headers=CSRF)
    assert r.status_code == 200, r.text
    applied = r.json()
    assert applied["status"] == "applied"
    assert applied["summary"]["cross_shelf_count"] == 2  # 丙 B01→A01、甲 A01→B01
    assert applied["summary"]["cross_level_count"] == 2  # 乙仍在 A01 未跨层
    db.expire_all()
    now = {cp.id: (cp.status, cp.shelf_level_code, cp.shelf_order) for cp in db.scalars(select(Copy)).all()}
    assert now[copies["丙"].id] == (COPY_ON_SHELF, "A01", 1)
    assert now[copies["乙"].id] == (COPY_ON_SHELF, "A01", 2)
    assert now[copies["甲"].id] == (COPY_ON_SHELF, "B01", 1)

    # 层位实拍已按新裁剪图更新；原照片文件不删除
    levels = c.get("/api/shelves/levels/A01").json()
    assert levels.get("photo_url"), "应用后层位实拍应更新"
    assert applied["summary"]["update_level_photos"] is True

    # 应用后解锁（可建新任务/写操作）
    assert c.get("/api/rearrange/status").json()["active_task"] is None
    assert c.post("/api/scan/sessions", json={"mode": "continuous", "target_level_code": "A01", "device_id": "pytest"}, headers=CSRF).status_code == 200
    audits = db.scalars(select(AuditLog).where(AuditLog.action == "shelf.rearrange.apply")).all()
    assert len(audits) == 1 and audits[0].after_json["slot_count"] == 3
    hist = c.get("/api/history", params={"action": "shelf", "limit": 20}).json()
    labels = [row.get("action_label") or "" for row in (hist.get("items") or [])]
    assert any("应用书架整理" in label for label in labels), labels

    # 4) 撤销：恢复原位置
    r = c.post(f"/api/rearrange/tasks/{task_id}/undo", headers=CSRF)
    assert r.status_code == 200, r.text
    undone = r.json()
    assert undone["status"] == "undone"
    db.expire_all()
    now = {cp.id: (cp.status, cp.shelf_level_code, cp.shelf_order) for cp in db.scalars(select(Copy)).all()}
    assert now[copies["甲"].id] == (COPY_ON_SHELF, "A01", 1)
    assert now[copies["乙"].id] == (COPY_ON_SHELF, "A01", 2)
    assert now[copies["丙"].id] == (COPY_ON_SHELF, "B01", 1)
    assert c.get("/api/rearrange/status").json()["active_task"] is None


def test_rearrange_unknown_placeholder_missing_pending_and_reshelve(auth_client, db, fake_ai):
    e1, e2, e3, copies = _seed_books(db)
    c = auth_client
    r = c.post("/api/rearrange/tasks", json={"scope_type": "levels", "scope": {"levels": ["A01"]}}, headers=CSRF)
    assert r.status_code == 200, r.text
    task_id = r.json()["id"]

    # 识别：甲匹配；第二个位置未知；乙未找到（缺失）
    fake_ai["by_level"] = {"A01": [{"candidate_id": e1.id, "spine_text": "整理测试甲"}, {"candidate_id": None, "spine_text": "", "unknown_reason": "太薄无字"}]}
    p = _upload_photo(c, task_id, "A01")
    photo = p.json()["photos"][0]
    r = c.post(f"/api/rearrange/tasks/{task_id}/photos/{photo['id']}/recognize", headers=CSRF)
    assert r.status_code == 200, r.text
    task = r.json()
    assert task["unresolved_slot_count"] == 1
    assert task["missing_count"] == 1 and task["unresolved_missing_count"] == 1
    assert task["can_apply"] is False
    # 缺失未解决 → 应用被拒
    bad = c.post(f"/api/rearrange/tasks/{task_id}/apply", json={}, headers=CSRF)
    assert bad.status_code == 422 and bad.json()["code"] == "REARRANGE_NOT_READY"

    # 把未知槽位改选为乙；乙仍未分配？——PATCH 指定乙后，乙自动从应到复本分配，缺失清零
    unknown_slot = next(s for s in task["slots"] if s["edition_id"] is None)
    r = c.patch(f"/api/rearrange/tasks/{task_id}/slots/{unknown_slot['id']}", json={"edition_id": e2.id}, headers=CSRF)
    assert r.status_code == 200, r.text
    task = r.json()
    assert task["unresolved_slot_count"] == 0 and task["missing_count"] == 0
    assert task["can_apply"] is True, task["blockers"]

    # 改为把乙标记为暂不上架：槽位变成复本不足 → 不可应用；再改回……
    r = c.post(f"/api/rearrange/tasks/{task_id}/missing/{copies['乙'].id}/resolve", json={"action": "pending_location"}, headers=CSRF)
    assert r.status_code == 200, r.text
    task = r.json()
    # 乙已标记暂不上架，但槽位仍指定乙 → 槽位无复本（copy_shortage）
    assert task["can_apply"] is False
    assert any(b["type"] == "copy_shortage" for b in task["blockers"])
    # 把槽位改回甲？用另一方案：将乙槽位删除，只留甲；乙待定位；应到甲已分配、乙已解决
    r = c.delete(f"/api/rearrange/tasks/{task_id}/slots/{unknown_slot['id']}", headers=CSRF)
    assert r.status_code == 200, r.text
    task = r.json()
    assert task["missing_count"] == 1  # 乙缺失但有 pending 标记
    assert task["unresolved_missing_count"] == 0
    assert task["can_apply"] is True, task["blockers"]

    r = c.post(f"/api/rearrange/tasks/{task_id}/apply", json={"update_level_photos": False}, headers=CSRF)
    assert r.status_code == 200, r.text
    applied = r.json()
    assert applied["summary"]["pending_location_count"] == 1
    db.expire_all()
    yi = db.get(Copy, copies["乙"].id)
    assert yi is not None and yi.status == COPY_PENDING_LOCATION and yi.shelf_level_code is None
    assert yi.last_location_code == "A01"
    assert db.scalar(select(RearrangeMissing).where(RearrangeMissing.task_id == task_id, RearrangeMissing.copy_id == yi.id)) is not None

    # 待定位复本可在书籍详情重新上架（现有 reshelve 接口已支持）
    r = c.post(f"/api/copies/{yi.id}/reshelve", json={"shelf_level_code": "A01"}, headers=CSRF)
    assert r.status_code == 200, r.text
    db.expire_all()
    yi = db.get(Copy, copies["乙"].id)
    assert yi.status == COPY_ON_SHELF and yi.shelf_level_code == "A01"


def test_rearrange_full_scope_and_undo_blocked_after_later_change(auth_client, db, fake_ai):
    e1, e2, e3, copies = _seed_books(db)
    c = auth_client
    r = c.post("/api/rearrange/tasks", json={"scope_type": "all", "scope": {}}, headers=CSRF)
    assert r.status_code == 200, r.text
    task = r.json()
    assert task["scope_type"] == "all" and task["expected_count"] == 3 and "全馆" in task["scope_label"]
    task_id = task["id"]
    # 全馆任务：只拍 A01 也能把 B01 的书移入（全馆候选/应到=全馆）
    fake_ai["by_level"] = {"A01": [{"candidate_id": e1.id, "spine_text": "整理测试甲"}, {"candidate_id": e2.id, "spine_text": "整理测试乙"}, {"candidate_id": e3.id, "spine_text": "整理测试丙"}]}
    p = _upload_photo(c, task_id, "A01")
    photo = p.json()["photos"][0]
    r = c.post(f"/api/rearrange/tasks/{task_id}/photos/{photo['id']}/recognize", headers=CSRF)
    assert r.status_code == 200, r.text
    task = r.json()
    assert task["slot_count"] == 3 and task["missing_count"] == 0 and task["can_apply"] is True, task["blockers"]
    r = c.post(f"/api/rearrange/tasks/{task_id}/apply", json={}, headers=CSRF)
    assert r.status_code == 200, r.text
    applied = r.json()
    assert applied["status"] == "applied"
    db.expire_all()
    all_copies = list(db.scalars(select(Copy)).all())
    assert {cp.shelf_level_code for cp in all_copies} == {"A01"}
    assert sorted(cp.shelf_order for cp in all_copies) == [1, 2, 3]

    # 应用后改动一册复本 → 撤销必须被拒绝，不覆盖后续操作
    moved = c.post(f"/api/copies/{copies['甲'].id}/move", json={"shelf_level_code": "A02"}, headers=CSRF)
    assert moved.status_code == 200, moved.text
    u = c.post(f"/api/rearrange/tasks/{task_id}/undo", headers=CSRF)
    assert u.status_code == 409, u.text
    assert u.json()["code"] == "REARRANGE_UNDO_BLOCKED"
    db.expire_all()
    assert db.get(Copy, copies["甲"].id).shelf_level_code == "A02"


def test_rearrange_missing_assign_to_target_level(auth_client, db, fake_ai):
    e1, e2, e3, copies = _seed_books(db)
    c = auth_client
    r = c.post("/api/rearrange/tasks", json={"scope_type": "levels", "scope": {"levels": ["A01", "B01"]}}, headers=CSRF)
    task_id = r.json()["id"]
    fake_ai["by_level"] = {
        "A01": [{"candidate_id": e1.id, "spine_text": "整理测试甲"}],
        "B01": [{"candidate_id": e3.id, "spine_text": "整理测试丙"}],
    }
    p1 = _upload_photo(c, task_id, "A01"); p2 = _upload_photo(c, task_id, "B01")
    pa = next(p for p in p1.json()["photos"] if p["target_level_code"] == "A01")
    pb = next(p for p in p2.json()["photos"] if p["target_level_code"] == "B01")
    assert c.post(f"/api/rearrange/tasks/{task_id}/photos/{pa['id']}/recognize", headers=CSRF).status_code == 200
    task = c.post(f"/api/rearrange/tasks/{task_id}/photos/{pb['id']}/recognize", headers=CSRF).json()
    assert task["missing_count"] == 1 and task["missing"][0]["title"] == "整理测试乙"
    assert task["can_apply"] is False
    # 缺失书放入 A01 末尾
    r = c.post(f"/api/rearrange/tasks/{task_id}/missing/{copies['乙'].id}/resolve", json={"action": "assign", "target_level_code": "A01"}, headers=CSRF)
    assert r.status_code == 200, r.text
    task = r.json()
    assert task["missing_count"] == 0 and task["can_apply"] is True, task["blockers"]
    slots = [s for s in task["slots"] if s["target_level_code"] == "A01"]
    assert [s["edition_id"] for s in slots] == [e1.id, e2.id]
    assert slots[-1]["copy_id"] == copies["乙"].id
    r = c.post(f"/api/rearrange/tasks/{task_id}/apply", json={}, headers=CSRF)
    assert r.status_code == 200, r.text
    db.expire_all()
    assert (db.get(Copy, copies["乙"].id).shelf_level_code, db.get(Copy, copies["乙"].id).shelf_order) == ("A01", 2)
    assert db.get(Copy, copies["丙"].id).shelf_level_code == "B01"


def test_rearrange_feature_flag_disabled(monkeypatch, auth_client):
    from types import SimpleNamespace
    from app.services import rearrange as rearrange_service

    monkeypatch.setattr(rearrange_service, "get_settings", lambda: SimpleNamespace(rearrange_enabled=False))
    r = auth_client.get("/api/rearrange/status")
    assert r.status_code == 200 and r.json()["enabled"] is False
    r = auth_client.post("/api/rearrange/scope-preview", json={"scope_type": "all"}, headers=CSRF)
    assert r.status_code == 404 and r.json()["code"] == "REARRANGE_DISABLED"


def test_rearrange_multi_photo_merge_and_cancel_unlock(auth_client, db, fake_ai):
    e1, e2, e3, copies = _seed_books(db)
    c = auth_client
    r = c.post("/api/rearrange/tasks", json={"scope_type": "levels", "scope": {"levels": ["A01"]}}, headers=CSRF)
    task_id = r.json()["id"]
    # 左图：甲、乙；右图：乙、丙（乙为重叠，应去重）
    fake_ai["queue"] = [
        [{"candidate_id": e1.id, "spine_text": "整理测试甲"}, {"candidate_id": e2.id, "spine_text": "整理测试乙"}],
        [{"candidate_id": e2.id, "spine_text": "整理测试乙"}, {"candidate_id": e3.id, "spine_text": "整理测试丙"}],
    ]
    p1 = _upload_photo(c, task_id, "A01")
    p2 = _upload_photo(c, task_id, "A01")
    assert p1.status_code == 200 and p2.status_code == 200
    photos = p2.json()["photos"]
    assert len(photos) == 2 and [p["sequence"] for p in photos] == [1, 2]
    for p in photos:
        r = c.post(f"/api/rearrange/tasks/{task_id}/photos/{p['id']}/recognize", headers=CSRF)
        assert r.status_code == 200, r.text
        task = r.json()
    assert task["slot_count"] == 3, [s["edition"] for s in task["slots"]]
    assert [s["edition_id"] for s in task["slots"]] == [e1.id, e2.id, e3.id]
    # 取消释放锁定
    r = c.post(f"/api/rearrange/tasks/{task_id}/cancel", headers=CSRF)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "canceled"
    assert c.get("/api/rearrange/status").json()["active_task"] is None
    # 取消后写操作恢复
    assert c.post("/api/scan/sessions", json={"mode": "continuous", "target_level_code": "A01", "device_id": "pytest"}, headers=CSRF).status_code == 200
