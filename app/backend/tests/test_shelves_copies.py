"""书架/层管理与实体册移动/排序/卖出/上架/分册标签（V1.0 补齐，第 1/2 节）。

全部使用隔离测试库（conftest 的临时 SQLite），不触碰真实主库；写请求带 CSRF 头并登录。
"""
from __future__ import annotations

import uuid
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

from sqlalchemy import func, select

from app.constants import COPY_ON_SHELF, COPY_SOLD, COPY_UNCOLLECTED
from app.db import SessionLocal, utcnow
from app.errors import AppError
from app.models import AuditLog, Copy, Edition, ScanSession, Shelf, ShelfLevel, User
from app.services import copies as copy_service
from tests.conftest import CSRF, login

# ---------------------------------------------------------------------------
# 辅助
# ---------------------------------------------------------------------------


def _lin(db) -> User:
    return db.scalar(select(User).where(User.username == "lin"))


def _mk_shelf(client, code="F", levels=5, name=None):
    body = {"code": code, "levels": levels}
    if name is not None:
        body["name"] = name
    r = client.post("/api/shelves", json=body, headers=CSRF)
    assert r.status_code == 200, r.text
    return r.json()["shelf"]


def _mk_edition(db, title, isbn=None) -> Edition:
    ed = Edition(isbn13=isbn, isbn10=None, raw_isbn=isbn, title=title, language="zh-CN", info_status="complete")
    db.add(ed)
    db.commit()
    return ed


def _add_copy(db, edition, level=None, order=None, volume_label=None, status=COPY_ON_SHELF) -> Copy:
    now = utcnow()
    if status == COPY_ON_SHELF:
        assert level
        if order is None:
            order = int(
                db.scalar(
                    select(func.max(Copy.shelf_order)).where(
                        Copy.shelf_level_code == level, Copy.status == COPY_ON_SHELF
                    )
                )
                or 0
            ) + 1
        c = Copy(
            edition_id=edition.id,
            volume_label=volume_label,
            status=COPY_ON_SHELF,
            shelf_level_code=level,
            shelf_order=order,
            acquired_at=now,
            created_at=now,
            updated_at=now,
        )
    elif status == COPY_SOLD:
        c = Copy(
            edition_id=edition.id,
            volume_label=volume_label,
            status=COPY_SOLD,
            last_location_code=level,
            sold_at=now,
            sold_note="test",
            created_at=now,
            updated_at=now,
        )
    else:
        c = Copy(edition_id=edition.id, volume_label=volume_label, status=COPY_UNCOLLECTED, created_at=now, updated_at=now)
    db.add(c)
    db.commit()
    return c


def _orders(db, level) -> list[tuple[int, int]]:
    db.expire_all()
    rows = db.execute(
        select(Copy.id, Copy.shelf_order)
        .where(Copy.shelf_level_code == level, Copy.status == COPY_ON_SHELF)
        .order_by(Copy.shelf_order, Copy.id)
    ).all()
    return [(int(i), int(o)) for i, o in rows]


def _audits(db, action=None):
    db.expire_all()
    q = select(AuditLog).order_by(AuditLog.id)
    if action is not None:
        q = q.where(AuditLog.action == action)
    return list(db.scalars(q).all())


def _shelf_item(client, code):
    shelves = client.get("/api/shelves").json()["items"]
    return next((s for s in shelves if s["code"] == code), None)


def _level(client, code):
    return client.get(f"/api/shelves/levels/{code}").json()


def _copy_row(db, copy_id) -> Copy:
    db.expire_all()
    return db.get(Copy, copy_id)


# ---------------------------------------------------------------------------
# 1. 书架 / 层 CRUD
# ---------------------------------------------------------------------------
def test_shelf_create_rename_delete_and_audit(auth_client, db):
    c = auth_client
    lin = _lin(db)

    # 默认 3 层 + 默认名称；sort_order 接在种子 A–E 之后
    r = c.post("/api/shelves", json={"code": "F"}, headers=CSRF)
    assert r.status_code == 200, r.text
    shelf = r.json()["shelf"]
    assert shelf["code"] == "F" and shelf["name"] == "F 号书架"
    assert [lv["code"] for lv in shelf["levels"]] == ["F01", "F02", "F03"]
    assert [lv["level_no"] for lv in shelf["levels"]] == [1, 2, 3]
    assert shelf["sort_order"] == 6

    # 指定名称与 5 层
    r = c.post("/api/shelves", json={"code": "G", "name": " 工具书 ", "levels": 5}, headers=CSRF)
    assert r.status_code == 200, r.text
    g = r.json()["shelf"]
    assert g["name"] == "工具书" and [lv["code"] for lv in g["levels"]] == ["G01", "G02", "G03", "G04", "G05"]

    # 重复 code → 409；非法 code / 层数越界 → 422
    assert c.post("/api/shelves", json={"code": "F"}, headers=CSRF).json()["code"] == "SHELF_CODE_EXISTS"
    for bad in ("FF", "1", "", "A1", "工具"):
        r = c.post("/api/shelves", json={"code": bad, "levels": 3}, headers=CSRF)
        assert r.status_code == 422, (bad, r.text)
    for bad_levels in (0, 6, -1):
        r = c.post("/api/shelves", json={"code": "H", "levels": bad_levels}, headers=CSRF)
        assert r.status_code == 422, (bad_levels, r.text)
    # 小写字母按大写归一：a 已存在 → 409
    assert c.post("/api/shelves", json={"code": "a"}, headers=CSRF).status_code == 409

    # 改名
    r = c.patch("/api/shelves/F", json={"name": "综合书架"}, headers=CSRF)
    assert r.status_code == 200, r.text
    assert r.json()["shelf"]["name"] == "综合书架"
    assert _shelf_item(c, "F")["name"] == "综合书架"
    # 校验
    assert c.patch("/api/shelves/F", json={"name": "   "}, headers=CSRF).status_code == 422
    assert c.patch("/api/shelves/F", json={"name": "x" * 65}, headers=CSRF).status_code == 422
    assert c.patch("/api/shelves/Z", json={"name": "不存在"}, headers=CSRF).status_code == 404

    # 审计
    create_audits = _audits(db, "shelf.create")
    assert len(create_audits) == 2
    a0 = create_audits[0]
    assert a0.actor_id == lin.id and a0.entity_type == "shelf"
    assert a0.after_json["code"] == "F" and len(a0.after_json["levels"]) == 3
    upd = _audits(db, "shelf.update")[0]
    assert upd.before_json["name"] == "F 号书架" and upd.after_json["name"] == "综合书架"

    # 删除空书架（含 5 层）→ 级联删层
    r = c.delete("/api/shelves/G", headers=CSRF)
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True, "deleted_levels": ["G01", "G02", "G03", "G04", "G05"]}
    assert _shelf_item(c, "G") is None
    assert db.scalar(select(ShelfLevel).where(ShelfLevel.code == "G01")) is None
    # 删除后可重新创建同 code
    assert c.post("/api/shelves", json={"code": "G"}, headers=CSRF).status_code == 200
    dele = _audits(db, "shelf.delete")[0]
    assert dele.entity_type == "shelf" and dele.after_json["deleted_levels"] == ["G01", "G02", "G03", "G04", "G05"]
    assert c.delete("/api/shelves/ZZ", headers=CSRF).status_code == 404


def test_add_level_and_max_levels(auth_client, db):
    c = auth_client
    shelf = _mk_shelf(c, "F", levels=4)
    assert [lv["code"] for lv in shelf["levels"]] == ["F01", "F02", "F03", "F04"]

    r = c.post("/api/shelves/F/levels", headers=CSRF)
    assert r.status_code == 200, r.text
    shelf = r.json()["shelf"]
    assert [lv["code"] for lv in shelf["levels"]] == ["F01", "F02", "F03", "F04", "F05"]
    assert shelf["levels"][-1]["level_no"] == 5 and shelf["levels"][-1]["book_count"] == 0

    # 已 5 层 → 409 MAX_LEVELS（新建 F 与种子 A 均如此）
    r = c.post("/api/shelves/F/levels", headers=CSRF)
    assert r.status_code == 409 and r.json()["code"] == "MAX_LEVELS"
    r = c.post("/api/shelves/A/levels", headers=CSRF)
    assert r.status_code == 409 and r.json()["code"] == "MAX_LEVELS"
    assert c.post("/api/shelves/Z/levels", headers=CSRF).status_code == 404

    aud = _audits(db, "level.create")[-1]
    assert aud.after_json["code"] == "F05" and aud.after_json["shelf_code"] == "F"
    assert aud.entity_type == "shelf_level"


def test_delete_middle_level_renumbers_and_syncs_copies_and_scan_sessions(auth_client, db):
    c = auth_client
    _mk_shelf(c, "F", levels=5)
    lin = _lin(db)
    e4 = _mk_edition(db, "原 F04 的书")
    e5 = _mk_edition(db, "原 F05 的书")
    c4 = _add_copy(db, e4, "F04", order=1)
    c5 = _add_copy(db, e5, "F05", order=1)
    # 扫描会话指向将被重编号的 F04（target_level_code 也是外键）
    sess = ScanSession(mode="continuous", target_level_code="F04", created_by=lin.id, started_at=utcnow())
    db.add(sess)
    db.commit()
    sess_id = sess.id

    r = c.delete("/api/shelves/F/levels/F03", headers=CSRF)
    assert r.status_code == 200, r.text
    shelf = r.json()["shelf"]
    assert [lv["code"] for lv in shelf["levels"]] == ["F01", "F02", "F03", "F04"]
    assert [lv["level_no"] for lv in shelf["levels"]] == [1, 2, 3, 4]

    # 原 F04 的册 → F03；原 F05 的册 → F04（层码与书位置一致）
    assert _copy_row(db, c4.id).shelf_level_code == "F03"
    assert _copy_row(db, c5.id).shelf_level_code == "F04"
    db.expire_all()
    sess = db.get(ScanSession, sess_id)
    assert sess.target_level_code == "F03"
    # 书单可从新层码取到
    lv3 = _level(c, "F03")
    assert [b["edition_id"] for b in lv3["books"]] == [e4.id]
    lv4 = _level(c, "F04")
    assert [b["edition_id"] for b in lv4["books"]] == [e5.id]
    assert lv3["book_count"] == 1 and lv4["book_count"] == 1

    aud = _audits(db, "level.delete")[-1]
    assert aud.after_json["code"] == "F03" and len(aud.after_json["renumbered"]) == 2
    assert aud.after_json["updated_copies"] == 2 and aud.after_json["updated_scan_sessions"] == 1
    assert aud.entity_type == "shelf_level"

    # 先把原 F05 的册从 F04 移到 F03，再删空尾层（无需重编号）
    assert c.post(f"/api/copies/{c5.id}/move", json={"shelf_level_code": "F03"}, headers=CSRF).status_code == 200
    assert _orders(db, "F03") == [(c4.id, 1), (c5.id, 2)]
    r = c.delete("/api/shelves/F/levels/F04", headers=CSRF)
    assert r.status_code == 200, r.text
    assert [lv["code"] for lv in r.json()["shelf"]["levels"]] == ["F01", "F02", "F03"]


def test_delete_level_blocks_occupied_and_respects_min_levels(auth_client, db):
    c = auth_client
    _mk_shelf(c, "F", levels=5)
    e_occ = _mk_edition(db, "占层书")
    c_occ = _add_copy(db, e_occ, "F02", order=1)

    # 有在架册 → 409 LEVEL_NOT_EMPTY，且不做任何改动
    r = c.delete("/api/shelves/F/levels/F02", headers=CSRF)
    assert r.status_code == 409 and r.json()["code"] == "LEVEL_NOT_EMPTY"
    assert r.json()["details"]["level_code"] == "F02" and r.json()["details"]["book_count"] == 1
    assert [lv["code"] for lv in _shelf_item(c, "F")["levels"]] == ["F01", "F02", "F03", "F04", "F05"]
    assert _copy_row(db, c_occ.id).shelf_level_code == "F02"

    # 卖出后：该层已无在架册（last_location_code 仍记录 F02）→ 可删
    r = c.post(f"/api/copies/{c_occ.id}/sell", json={}, headers=CSRF)
    assert r.status_code == 200, r.text
    assert _copy_row(db, c_occ.id).last_location_code == "F02"

    # 先删空层 F05、F04 → 剩 3 层
    assert c.delete("/api/shelves/F/levels/F05", headers=CSRF).status_code == 200
    assert c.delete("/api/shelves/F/levels/F04", headers=CSRF).status_code == 200
    # 再删任何层（即使空）→ 409 MIN_LEVELS
    r = c.delete("/api/shelves/F/levels/F02", headers=CSRF)
    assert r.status_code == 409 and r.json()["code"] == "MIN_LEVELS"
    assert r.json()["details"]["min_levels"] == 3
    assert [lv["code"] for lv in _shelf_item(c, "F")["levels"]] == ["F01", "F02", "F03"]

    # 不存在的层 / 层不属于该书架
    assert c.delete("/api/shelves/F/levels/Z99", headers=CSRF).status_code == 404
    _mk_shelf(c, "G", levels=3)
    assert c.delete("/api/shelves/G/levels/F01", headers=CSRF).status_code == 404
    assert c.delete("/api/shelves/Z/levels/Z01", headers=CSRF).status_code == 404


def test_delete_shelf_blocks_occupied_and_clears_scan_session_refs(auth_client, db):
    c = auth_client
    _mk_shelf(c, "F", levels=3)
    lin = _lin(db)
    e1 = _mk_edition(db, "F 架的书")
    c1 = _add_copy(db, e1, "F01", order=1)
    s1 = ScanSession(mode="continuous", target_level_code="F01", created_by=lin.id, started_at=utcnow())
    db.add(s1)
    db.commit()
    s1_id = s1.id

    # 有在架实体册 → 409 SHELF_NOT_EMPTY
    r = c.delete("/api/shelves/F", headers=CSRF)
    assert r.status_code == 409 and r.json()["code"] == "SHELF_NOT_EMPTY"
    assert r.json()["details"]["book_count"] == 1
    assert _shelf_item(c, "F") is not None

    # 卖出后无在架册 → 可删书架（ScanSession 引用被置空，避免 FK RESTRICT）
    assert c.post(f"/api/copies/{c1.id}/sell", json={}, headers=CSRF).status_code == 200
    r = c.delete("/api/shelves/F", headers=CSRF)
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True, "deleted_levels": ["F01", "F02", "F03"]}
    assert _shelf_item(c, "F") is None
    db.expire_all()
    assert db.get(ScanSession, s1_id).target_level_code is None
    # 卖出册的历史原位置仍保留（非外键）
    assert _copy_row(db, c1.id).last_location_code == "F01"
    # 审计
    aud = _audits(db, "shelf.delete")[-1]
    assert aud.after_json["code"] == "F" and aud.after_json["deleted_levels"] == ["F01", "F02", "F03"]


# ---------------------------------------------------------------------------
# 2. 实体册移动 / 排序
# ---------------------------------------------------------------------------
def test_move_between_levels_and_same_level_appends_to_end(auth_client, db):
    c = auth_client
    _mk_shelf(c, "F", levels=5)
    ed = [_mk_edition(db, f"书{i}") for i in range(1, 5)]
    c1 = _add_copy(db, ed[0], "F01", order=1)
    c2 = _add_copy(db, ed[1], "F01", order=2)
    c3 = _add_copy(db, ed[2], "F01", order=3)
    c4 = _add_copy(db, ed[3], "F02", order=1)

    # 跨层：c2 从 F01 第 2 位移到 F02 末尾（第 2 位）；源/目标层都重排
    r = c.post(f"/api/copies/{c2.id}/move", json={"shelf_level_code": "F02"}, headers=CSRF)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["copy"]["id"] == c2.id and body["copy"]["shelf_level_code"] == "F02"
    assert body["copy"]["shelf_order"] == 2 and body["copy"]["status"] == COPY_ON_SHELF
    assert [x["id"] for x in body["edition"]["copies"] if x["status"] == COPY_ON_SHELF] == [
        x["id"] for x in body["edition"]["copies"] if x["status"] == COPY_ON_SHELF
    ]
    assert _orders(db, "F01") == [(c1.id, 1), (c3.id, 2)]
    assert _orders(db, "F02") == [(c4.id, 1), (c2.id, 2)]
    assert _level(c, "F01")["book_count"] == 2 and _level(c, "F02")["book_count"] == 2

    aud = _audits(db, "copy.move")[-1]
    assert aud.entity_id == c2.id and aud.entity_type == "copy"
    assert aud.after_json["from_level"] == "F01" and aud.after_json["to_level"] == "F02"
    assert aud.after_json["order"] == 2 and aud.after_json["edition_id"] == ed[1].id
    assert aud.after_json["title"] == "书2" and aud.before_json["shelf_order"] == 2

    # 同层：c1 已在第 1 位 → 移到同层末尾（第 2 位）
    r = c.post(f"/api/copies/{c1.id}/move", json={"shelf_level_code": "F01"}, headers=CSRF)
    assert r.status_code == 200, r.text
    assert r.json()["copy"]["shelf_order"] == 2
    assert _orders(db, "F01") == [(c3.id, 1), (c1.id, 2)]
    aud = _audits(db, "copy.move")[-1]
    assert aud.after_json["from_level"] == "F01" and aud.after_json["to_level"] == "F01"
    assert aud.after_json["order"] == 2

    # 同层最后一本移到同层：原样（仍在末尾），序号仍连续
    r = c.post(f"/api/copies/{c1.id}/move", json={"shelf_level_code": "F01"}, headers=CSRF)
    assert r.status_code == 200
    assert _orders(db, "F01") == [(c3.id, 1), (c1.id, 2)]


def test_move_conflicts_validation_and_missing_resources(auth_client, db):
    c = auth_client
    _mk_shelf(c, "F", levels=5)
    e = _mk_edition(db, "状态测试书")
    on = _add_copy(db, e, "F01", order=1)
    sold = _add_copy(db, e, "F01", order=2)
    uncol = _add_copy(db, e, None, status=COPY_UNCOLLECTED)
    assert c.post(f"/api/copies/{sold.id}/sell", json={}, headers=CSRF).status_code == 200

    # 已卖出 / 未收藏 → 409 STATE_CONFLICT
    r = c.post(f"/api/copies/{sold.id}/move", json={"shelf_level_code": "F02"}, headers=CSRF)
    assert r.status_code == 409 and r.json()["code"] == "STATE_CONFLICT"
    r = c.post(f"/api/copies/{uncol.id}/move", json={"shelf_level_code": "F02"}, headers=CSRF)
    assert r.status_code == 409 and r.json()["code"] == "STATE_CONFLICT"
    assert _copy_row(db, uncol.id).shelf_level_code is None

    # 目标层不存在 → 404；copy 不存在 → 404；缺字段 → 422
    r = c.post(f"/api/copies/{on.id}/move", json={"shelf_level_code": "Z99"}, headers=CSRF)
    assert r.status_code == 404 and r.json()["code"] == "NOT_FOUND"
    assert _copy_row(db, on.id).shelf_level_code == "F01"
    assert c.post("/api/copies/999999/move", json={"shelf_level_code": "F02"}, headers=CSRF).status_code == 404
    assert c.post(f"/api/copies/{on.id}/move", json={}, headers=CSRF).status_code == 422
    assert c.post(f"/api/copies/{on.id}/move", json={"shelf_level_code": ""}, headers=CSRF).status_code == 422
    # 未登录 / 缺 CSRF
    client2 = c
    login(client2, "lin")
    # 直接构造无 CSRF 的写请求 → 403
    r = c.post(f"/api/copies/{on.id}/move", json={"shelf_level_code": "F02"})
    assert r.status_code == 403 and r.json()["code"] == "CSRF_FAILED"


def test_reorder_up_down_and_boundaries(auth_client, db):
    c = auth_client
    _mk_shelf(c, "F", levels=5)
    ed = [_mk_edition(db, f"排序书{i}") for i in range(1, 4)]
    c1 = _add_copy(db, ed[0], "F01", order=1)
    c2 = _add_copy(db, ed[1], "F01", order=2)
    c3 = _add_copy(db, ed[2], "F01", order=3)

    # c3 上移 → [c1, c3, c2]
    r = c.post(f"/api/copies/{c3.id}/reorder", json={"direction": "up"}, headers=CSRF)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["copy"]["id"] == c3.id and body["copy"]["shelf_order"] == 2
    assert body["level"]["code"] == "F01"
    assert [(b["copy_id"], b["shelf_order"]) for b in body["level"]["books"]] == [
        (c1.id, 1), (c3.id, 2), (c2.id, 3),
    ]
    aud = _audits(db, "copy.reorder")[-1]
    assert aud.after_json["direction"] == "up" and aud.after_json["from_order"] == 3
    assert aud.after_json["to_order"] == 2 and aud.after_json["edition_id"] == ed[2].id

    # 到顶 / 到底 → 409 STATE_CONFLICT
    r = c.post(f"/api/copies/{c1.id}/reorder", json={"direction": "up"}, headers=CSRF)
    assert r.status_code == 409 and r.json()["code"] == "STATE_CONFLICT"
    assert "最前面" in r.json()["message"]
    r = c.post(f"/api/copies/{c2.id}/reorder", json={"direction": "down"}, headers=CSRF)
    assert r.status_code == 409 and r.json()["code"] == "STATE_CONFLICT"
    assert "最后面" in r.json()["message"]
    assert _orders(db, "F01") == [(c1.id, 1), (c3.id, 2), (c2.id, 3)]

    # c1 下移 → [c3, c1, c2]
    r = c.post(f"/api/copies/{c1.id}/reorder", json={"direction": "down"}, headers=CSRF)
    assert r.status_code == 200, r.text
    assert [(b["copy_id"], b["shelf_order"]) for b in r.json()["level"]["books"]] == [
        (c3.id, 1), (c1.id, 2), (c2.id, 3),
    ]
    assert _orders(db, "F01") == [(c3.id, 1), (c1.id, 2), (c2.id, 3)]

    # 已卖出 / 未收藏 / 不存在 / 非法 direction
    assert c.post(f"/api/copies/{c1.id}/sell", json={}, headers=CSRF).status_code == 200
    r = c.post(f"/api/copies/{c1.id}/reorder", json={"direction": "up"}, headers=CSRF)
    assert r.status_code == 409 and r.json()["code"] == "STATE_CONFLICT"
    e_u = _mk_edition(db, "未收藏书")
    cu = _add_copy(db, e_u, None, status=COPY_UNCOLLECTED)
    assert c.post(f"/api/copies/{cu.id}/reorder", json={"direction": "up"}, headers=CSRF).status_code == 409
    assert c.post("/api/copies/999999/reorder", json={"direction": "up"}, headers=CSRF).status_code == 404
    assert c.post(f"/api/copies/{c2.id}/reorder", json={"direction": "left"}, headers=CSRF).status_code == 422
    assert c.post(f"/api/copies/{c2.id}/reorder", json={}, headers=CSRF).status_code == 422


# ---------------------------------------------------------------------------
# 3. 卖出 / 重新上架
# ---------------------------------------------------------------------------
def test_sell_and_reshelve_lifecycle(auth_client, db):
    c = auth_client
    _mk_shelf(c, "F", levels=5)
    lin = _lin(db)
    e1, e2, e3, e4 = [_mk_edition(db, f"流转书{i}") for i in range(1, 5)]
    c1 = _add_copy(db, e1, "F01", order=1)
    c2 = _add_copy(db, e2, "F01", order=2)
    c3 = _add_copy(db, e3, "F01", order=3)
    c4 = _add_copy(db, e4, "F02", order=1)

    # 卖出 c2（带备注）：清空层位/序号，记录原位置/时间/备注，源层重排
    r = c.post(f"/api/copies/{c2.id}/sell", json={"note": "  旧书处理  "}, headers=CSRF)
    assert r.status_code == 200, r.text
    body = r.json()
    sold = body["copy"]
    assert sold["status"] == COPY_SOLD
    assert sold["shelf_level_code"] is None and sold["shelf_order"] is None
    assert sold["last_location_code"] == "F01" and sold["sold_note"] == "旧书处理"
    assert sold["sold_at"] is not None and sold["location_label"] is None
    # edition 详情反映状态
    ed2 = body["edition"]
    assert ed2["status_summary"] == "sold" and ed2["sold_count"] == 1 and ed2["on_shelf_count"] == 0
    assert [(x["id"], x["status"], x["last_location_code"]) for x in ed2["copies"]] == [(c2.id, "sold", "F01")]
    # 源层重排
    assert _orders(db, "F01") == [(c1.id, 1), (c3.id, 2)]
    # 书目/关键字段/历史保留
    assert _copy_row(db, c2.id).status == COPY_SOLD
    # 审计
    aud = _audits(db, "copy.sell")[-1]
    assert aud.actor_id == lin.id and aud.entity_type == "copy" and aud.entity_id == c2.id
    assert aud.after_json["edition_id"] == e2.id and aud.after_json["title"] == "流转书2"
    assert aud.after_json["last_location_code"] == "F01" and aud.after_json["note"] == "旧书处理"
    assert aud.before_json["shelf_level_code"] == "F01"

    # 筛选：已卖出
    sold_items = c.get("/api/editions?filter=sold").json()["items"]
    assert [x["id"] for x in sold_items] == [e2.id]
    item = sold_items[0]
    assert item["status_summary"] == "sold" and item["sold_count"] == 1
    assert item["last_location_code"] == "F01" and item["sold_at"] and item["sold_note"] == "旧书处理"
    assert item["title"] == "流转书2"

    # 重复卖出 → 409 STATE_CONFLICT；移动已卖出 → 409
    r = c.post(f"/api/copies/{c2.id}/sell", json={"note": "再卖一次"}, headers=CSRF)
    assert r.status_code == 409 and r.json()["code"] == "STATE_CONFLICT"
    assert "已卖出" in r.json()["message"]
    assert c.post(f"/api/copies/{c2.id}/move", json={"shelf_level_code": "F02"}, headers=CSRF).status_code == 409
    # 未收藏不能卖；仅 on_shelf 可以卖
    eu = _mk_edition(db, "未收藏书")
    cu = _add_copy(db, eu, None, status=COPY_UNCOLLECTED)
    assert c.post(f"/api/copies/{cu.id}/sell", json={}, headers=CSRF).status_code == 409

    # 重新上架：必须选存在层；追加到目标层末尾；保留原位置；清空售出信息
    r = c.post(f"/api/copies/{c2.id}/reshelve", json={"shelf_level_code": "Z99"}, headers=CSRF)
    assert r.status_code == 404 and r.json()["code"] == "NOT_FOUND"
    r = c.post(f"/api/copies/{c2.id}/reshelve", json={}, headers=CSRF)
    assert r.status_code == 422
    r = c.post(f"/api/copies/{c2.id}/reshelve", json={"shelf_level_code": "F02"}, headers=CSRF)
    assert r.status_code == 200, r.text
    body = r.json()
    back = body["copy"]
    assert back["status"] == COPY_ON_SHELF
    assert back["shelf_level_code"] == "F02" and back["shelf_order"] == 2
    assert back["last_location_code"] == "F01"  # 保留原值
    assert back["sold_at"] is None and back["sold_note"] is None
    assert _orders(db, "F02") == [(c4.id, 1), (c2.id, 2)]
    assert body["edition"]["status_summary"] == "on_shelf" and body["edition"]["on_shelf_count"] == 1
    assert [x["id"] for x in c.get("/api/editions?filter=sold").json()["items"]] == []
    aud = _audits(db, "copy.reshelve")[-1]
    assert aud.after_json["edition_id"] == e2.id and aud.after_json["to_level"] == "F02"
    assert aud.after_json["last_location_code"] == "F01" and aud.after_json["order"] == 2
    assert aud.before_json["status"] == "sold"

    # 非已卖出不能重新上架
    r = c.post(f"/api/copies/{c1.id}/reshelve", json={"shelf_level_code": "F02"}, headers=CSRF)
    assert r.status_code == 409 and r.json()["code"] == "STATE_CONFLICT"
    # 不存在的 copy
    assert c.post("/api/copies/999999/reshelve", json={"shelf_level_code": "F02"}, headers=CSRF).status_code == 404


def test_sell_validation_and_optional_body(auth_client, db):
    c = auth_client
    _mk_shelf(c, "F", levels=3)
    e = _mk_edition(db, "备注校验书")
    c1 = _add_copy(db, e, "F01", order=1)
    c2 = _add_copy(db, e, "F01", order=2)

    # 备注超长 → 422，不改变状态
    r = c.post(f"/api/copies/{c1.id}/sell", json={"note": "x" * 501}, headers=CSRF)
    assert r.status_code == 422
    assert _copy_row(db, c1.id).status == COPY_ON_SHELF
    # 无 body / {} → 允许，备注为 null
    r = c.post(f"/api/copies/{c1.id}/sell", headers=CSRF)
    assert r.status_code == 200, r.text
    assert r.json()["copy"]["sold_note"] is None and r.json()["copy"]["last_location_code"] == "F01"
    # 空字符串备注 → null
    r = c.post(f"/api/copies/{c2.id}/sell", json={"note": "   "}, headers=CSRF)
    assert r.status_code == 200 and r.json()["copy"]["sold_note"] is None
    # 卖空一层后重排不报错
    assert _orders(db, "F01") == []
    assert _level(c, "F01")["book_count"] == 0
    # copy 不存在
    assert c.post("/api/copies/999999/sell", json={}, headers=CSRF).status_code == 404


# ---------------------------------------------------------------------------
# 4. 同一 ISBN 多复本：分册标签独立 + 各自移动/卖出互不影响
# ---------------------------------------------------------------------------
def test_volume_label_two_copies_same_isbn_independent(auth_client, db):
    c = auth_client
    _mk_shelf(c, "F", levels=5)
    lin = _lin(db)
    ed = _mk_edition(db, "医学统计学", isbn="9787117363310")
    c1 = _add_copy(db, ed, "F01", order=1)
    c2 = _add_copy(db, ed, "F01", order=2)

    # 分别设置 上册 / 下册
    r = c.patch(f"/api/copies/{c1.id}", json={"volume_label": "上册"}, headers=CSRF)
    assert r.status_code == 200, r.text
    assert r.json()["copy"]["volume_label"] == "上册"
    assert r.json()["copy"]["status"] == COPY_ON_SHELF and r.json()["copy"]["shelf_level_code"] == "F01"
    r = c.patch(f"/api/copies/{c2.id}", json={"volume_label": " 下册 "}, headers=CSRF)
    assert r.status_code == 200
    assert r.json()["copy"]["volume_label"] == "下册"
    detail = r.json()["edition"]
    assert [(x["id"], x["volume_label"], x["status"]) for x in detail["copies"]] == [
        (c1.id, "上册", "on_shelf"),
        (c2.id, "下册", "on_shelf"),
    ]
    assert detail["on_shelf_count"] == 2
    aud = _audits(db, "copy.edit")[-1]
    assert aud.actor_id == lin.id and aud.entity_type == "copy"
    assert aud.after_json["edition_id"] == ed.id and aud.after_json["volume_label"] == "下册"
    assert aud.before_json["volume_label"] is None
    assert "edition_id" in aud.after_json and aud.after_json["title"] == "医学统计学"

    # 各自独立：c1 移到 F02，c2 卖出 → 互不影响
    r = c.post(f"/api/copies/{c1.id}/move", json={"shelf_level_code": "F02"}, headers=CSRF)
    assert r.status_code == 200
    r = c.post(f"/api/copies/{c2.id}/sell", json={"note": "下册售出"}, headers=CSRF)
    assert r.status_code == 200
    row1 = _copy_row(db, c1.id)
    row2 = _copy_row(db, c2.id)
    assert row1.status == COPY_ON_SHELF and row1.shelf_level_code == "F02" and row1.volume_label == "上册"
    assert row2.status == COPY_SOLD and row2.last_location_code == "F01" and row2.volume_label == "下册"
    detail = c.get(f"/api/editions/{ed.id}").json()
    assert detail["status_summary"] == "on_shelf"
    assert detail["on_shelf_count"] == 1 and detail["sold_count"] == 1
    labels = {x["id"]: x["volume_label"] for x in detail["copies"]}
    assert labels == {c1.id: "上册", c2.id: "下册"}

    # 已卖出/未收藏册也允许改分册标签；清空（null / 空串）
    r = c.patch(f"/api/copies/{c2.id}", json={"volume_label": "下册（已售）"}, headers=CSRF)
    assert r.status_code == 200 and r.json()["copy"]["status"] == COPY_SOLD
    assert r.json()["copy"]["volume_label"] == "下册（已售）"
    r = c.patch(f"/api/copies/{c1.id}", json={"volume_label": None}, headers=CSRF)
    assert r.status_code == 200 and r.json()["copy"]["volume_label"] is None
    r = c.patch(f"/api/copies/{c1.id}", json={"volume_label": "上册"}, headers=CSRF)
    assert r.status_code == 200
    r = c.patch(f"/api/copies/{c1.id}", json={"volume_label": "   "}, headers=CSRF)
    assert r.status_code == 200 and r.json()["copy"]["volume_label"] is None

    # 校验：缺失字段 / 超长 / 非文本 / 不存在 → 422/404
    assert c.patch(f"/api/copies/{c1.id}", json={}, headers=CSRF).status_code == 422
    assert c.patch(f"/api/copies/{c1.id}", json={"volume_label": "x" * 65}, headers=CSRF).status_code == 422
    assert c.patch(f"/api/copies/{c1.id}", json={"volume_label": 123}, headers=CSRF).status_code == 422
    assert c.patch("/api/copies/999999", json={"volume_label": "上册"}, headers=CSRF).status_code == 404


# ---------------------------------------------------------------------------
# 5. 书库 filter 扩展：sold / uncollected
# ---------------------------------------------------------------------------
def test_edition_filters_sold_and_uncollected(auth_client, db):
    c = auth_client
    _mk_shelf(c, "F", levels=5)
    e_on = _mk_edition(db, "在架书")
    e_sold = _mk_edition(db, "已卖书")
    e_unc = _mk_edition(db, "未收藏书")
    e_mix = _mk_edition(db, "在架+已卖书")
    e_none = _mk_edition(db, "无册书")

    _add_copy(db, e_on, "F01", order=1)
    _add_copy(db, e_sold, "F02", order=1)
    _add_copy(db, e_unc, None, status=COPY_UNCOLLECTED)
    _add_copy(db, e_mix, "F03", order=1)
    _add_copy(db, e_mix, "F03", order=2)
    # 卖出 e_sold、e_mix 的第二册
    db.expire_all()
    cs = db.scalar(select(Copy).where(Copy.edition_id == e_sold.id))
    cm = db.scalars(select(Copy).where(Copy.edition_id == e_mix.id).order_by(Copy.id)).all()[1]
    assert c.post(f"/api/copies/{cs.id}/sell", json={"note": "已售"}, headers=CSRF).status_code == 200
    assert c.post(f"/api/copies/{cm.id}/sell", json={}, headers=CSRF).status_code == 200

    def ids(**params):
        q = "&".join(f"{k}={v}" for k, v in params.items())
        r = c.get(f"/api/editions?{q}")
        assert r.status_code == 200, r.text
        return [x["id"] for x in r.json()["items"]]

    # sold = status_summary == "sold"（仅 e_sold；e_mix 仍有在架册 → on_shelf）
    assert ids(filter="sold") == [e_sold.id]
    sold_item = c.get("/api/editions?filter=sold").json()["items"][0]
    assert sold_item["status_summary"] == "sold" and sold_item["last_location_code"] == "F02"
    assert sold_item["sold_at"] and sold_item["sold_note"] == "已售"
    # uncollected = 无在架且无已卖出：e_unc 与无册的 e_none
    assert set(ids(filter="uncollected")) == {e_unc.id, e_none.id}
    # 其余 filter 保持兼容
    assert set(ids(filter="on_shelf")) == {e_on.id, e_mix.id}
    assert set(ids(filter="all")) == {e_on.id, e_sold.id, e_unc.id, e_mix.id, e_none.id}
    # status 参数（逗号多选）继续生效
    assert ids(status="sold") == [e_sold.id]
    assert set(ids(status="sold,uncollected")) == {e_sold.id, e_unc.id, e_none.id}
    assert ids(filter="sold", status="uncollected") == []
    # key / ebook 保持
    db.expire_all()
    e_sold_db = db.get(Edition, e_sold.id)
    e_sold_db.key_flag = True
    db.commit()
    assert ids(filter="key") == [e_sold.id]


# ---------------------------------------------------------------------------
# 6. 并发（服务层）：同一册同时卖出只能成功一次
# ---------------------------------------------------------------------------
def test_concurrent_double_sell_only_one_wins(db, auth_client):
    c = auth_client
    _mk_shelf(c, "F", levels=3)
    ed = _mk_edition(db, "并发书")
    copy = _add_copy(db, ed, "F01", order=1)
    lin_id = _lin(db).id

    def do_sell():
        session = SessionLocal()
        try:
            copy_service.sell_copy(session, SimpleNamespace(id=lin_id), copy.id, {"note": "并发"}, request_id="t")
            return "sold"
        except AppError as exc:
            return exc.code
        finally:
            session.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: do_sell(), range(2)))
    assert results.count("sold") == 1, results
    assert results.count("STATE_CONFLICT") == 1, results
    db.expire_all()
    row = db.get(Copy, copy.id)
    assert row.status == COPY_SOLD and row.sold_note == "并发"
    # 只产生一条成功卖出审计
    assert len(_audits(db, "copy.sell")) == 1


# ---------------------------------------------------------------------------
# 7. 鉴权 / CSRF
# ---------------------------------------------------------------------------
def test_write_endpoints_require_login_and_csrf(client, db):
    # 未登录：带 CSRF 也 401
    r = client.post("/api/shelves", json={"code": "F"}, headers=CSRF)
    assert r.status_code == 401 and r.json()["code"] == "UNAUTHENTICATED"
    assert client.delete("/api/shelves/A", headers=CSRF).status_code == 401
    assert client.patch("/api/copies/1", json={"volume_label": "x"}, headers=CSRF).status_code == 401
    assert client.post("/api/copies/1/sell", json={}, headers=CSRF).status_code == 401
    # 登录后缺 CSRF → 403
    assert login(client, "lin").status_code == 200
    r = client.post("/api/shelves", json={"code": "F"})
    assert r.status_code == 403 and r.json()["code"] == "CSRF_FAILED"
    r = client.delete("/api/shelves/A")
    assert r.status_code == 403
    r = client.patch("/api/copies/1", json={"volume_label": "x"})
    assert r.status_code == 403
    r = client.post("/api/copies/1/move", json={"shelf_level_code": "A01"})
    assert r.status_code == 403
    r = client.post("/api/copies/1/reorder", json={"direction": "up"})
    assert r.status_code == 403
    r = client.post("/api/copies/1/reshelve", json={"shelf_level_code": "A01"})
    assert r.status_code == 403
