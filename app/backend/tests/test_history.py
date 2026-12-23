"""操作记录（书目历史 + 全局历史）测试（V1.0 补齐，第 5 节）。

覆盖：操作人（display_name/系统）、时间、action_label 中文映射、摘要、details；
书目历史收录范围（书目/全部复本/电子书/after.edition_id）；全局历史排除 auth.*；
action 精确/多值/通配/类别键；before_id 游标与 limit 校验；已删除书目/复本兜底。
"""
from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import select

from app.db import utcnow
from app.models import AuditLog, Copy, EbookFile, Edition, User
from app.services.audit import record_audit
from tests.conftest import CSRF, login


def _lin(db) -> User:
    return db.scalar(select(User).where(User.username == "lin"))


def _zhou(db) -> User:
    return db.scalar(select(User).where(User.username == "zhou"))


def _post(client, url, body=None, expect=200):
    r = client.post(url, json=body if body is not None else {}, headers=CSRF)
    assert r.status_code == expect, (url, r.status_code, r.text)
    return r.json()


def _patch(client, url, body, expect=200):
    r = client.patch(url, json=body, headers=CSRF)
    assert r.status_code == expect, (url, r.status_code, r.text)
    return r.json()


def _seed_scenario(client, db):
    """构造一套覆盖全部动作类别的真实操作 + 其他任务审计形状。返回关键 id。"""
    lin = _lin(db)
    zhou = _zhou(db)
    current_title = "历史测试书（修订）"

    # ---- 书架/层管理 ----
    shelf = _post(client, "/api/shelves", {"code": "F", "levels": 4})["shelf"]  # 默认名 F 号书架
    assert shelf["name"] == "F 号书架"
    assert [lv["code"] for lv in shelf["levels"]] == ["F01", "F02", "F03", "F04"]
    _patch(client, "/api/shelves/F", {"name": "历史测试架"})  # shelf.update
    shelf = _post(client, "/api/shelves/F/levels")["shelf"]  # level.create F05
    assert [lv["code"] for lv in shelf["levels"]] == ["F01", "F02", "F03", "F04", "F05"]
    shelf = client.delete("/api/shelves/F/levels/F04", headers=CSRF).json()["shelf"]  # level.delete（重编号 F05→F04）
    assert [lv["code"] for lv in shelf["levels"]] == ["F01", "F02", "F03", "F04"]

    # ---- 书目 E1 + 复本（手动入库、加复本、移动、排序、分册、编辑、重点、卖出、上架）----
    created = _post(client, "/api/editions/manual", {"title": "历史测试书", "shelf_level_code": "F01"})
    e1 = created["edition"]["id"]
    c1 = created["copy"]["id"]
    added = _post(client, f"/api/editions/{e1}/copies", {"client_uuid": str(uuid.uuid4()), "shelf_level_code": "F01"})
    c2 = added["copy"]["id"]

    _post(client, f"/api/copies/{c2}/move", {"shelf_level_code": "F03"})  # copy.move F01→F03
    _post(client, f"/api/copies/{c2}/move", {"shelf_level_code": "F01"})  # copy.move F03→F01（末尾）
    _post(client, f"/api/copies/{c2}/reorder", {"direction": "up"})  # copy.reorder
    _patch(client, f"/api/copies/{c1}", {"volume_label": "上册"})  # copy.edit（小林）
    _patch(client, f"/api/editions/{e1}", {"title": current_title, "publisher": "测试出版社"})  # edition.edit
    _post(client, f"/api/editions/{e1}/key", {"key_flag": True})  # edition.key
    sold = _post(client, f"/api/copies/{c2}/sell", {"note": "测试售出"})  # copy.sell
    assert sold["copy"]["last_location_code"] == "F01"
    _post(client, f"/api/copies/{c2}/reshelve", {"shelf_level_code": "F02"})  # copy.reshelve

    # 另一位成员（小周）修改分册标签 → 验证 actor_name
    assert login(client, "zhou").status_code == 200
    _patch(client, f"/api/copies/{c1}", {"volume_label": "上册（小周改）"})  # copy.edit（小周）
    assert login(client, "lin").status_code == 200

    # ---- 另一本书 E2（验证书目历史隔离 + 全局多书目）----
    e2_created = _post(client, "/api/editions/manual", {"title": "另一本书", "shelf_level_code": "F02"})
    e2 = e2_created["edition"]["id"]
    c_e2 = e2_created["copy"]["id"]
    _patch(client, f"/api/editions/{e2}", {"title": "另一本书（改）"})
    _post(client, f"/api/copies/{c_e2}/sell", {"note": "另一本售出"})

    # ---- 其他任务审计形状（ebook / import / backup / scan.undo / scan.p0 / 系统）----
    ebook = EbookFile(
        edition_id=e1,
        filename="历史测试书.pdf",
        stored_name="hist-ebook.pdf",
        format="pdf",
        mime="application/pdf",
        size_bytes=1234,
        sha256="a" * 64,
        uploaded_by=lin.id,
    )
    db.add(ebook)
    db.commit()
    record_audit(
        db, lin.id, "ebook.upload", "ebook", ebook.id,
        after={"edition_id": e1, "title": current_title, "filename": "历史测试书.pdf", "format": "pdf"},
        request_id="hist-ebook",
    )
    record_audit(
        db, lin.id, "ebook.status", "edition", e1,
        after={"edition_id": e1, "title": current_title, "ebook_status": "have"}, request_id="hist-ebook",
    )
    record_audit(
        db, lin.id, "ebook.delete", "ebook", ebook.id,
        after={"edition_id": e1, "title": current_title, "filename": "历史测试书.pdf"}, request_id="hist-ebook",
    )
    record_audit(
        db, lin.id, "scan.undo", "scan_entry", 424242,
        after={"edition_id": e1, "copy_id": c2, "title": current_title}, request_id="hist-scan",
    )
    record_audit(
        db, lin.id, "scan.p0", "p0_sample", 999,
        after={"edition_id": e1, "isbn13": None, "title": current_title, "sample_type": "shelf_A01"},
        request_id="hist-p0",
    )
    record_audit(
        db, lin.id, "scan.create", "edition", e1,
        after={"isbn13": None, "target_level_code": "F01", "copy_id": c1, "shelf_order": 1}, request_id="hist-scan",
    )
    record_audit(
        db, lin.id, "scan.duplicate", "edition", e1,
        after={"isbn13": None, "target_level_code": "F01"}, request_id="hist-scan",
    )
    record_audit(
        db, lin.id, "scan.session.create", "scan_session", 555,
        after={"mode": "continuous", "target_level_code": "F01"}, request_id="hist-scan",
    )
    record_audit(
        db, lin.id, "edition.import", "edition", e1,
        after={
            "edition_id": e1, "row": 2, "action": "created", "title": current_title,
            "isbn13": None, "filename": "导入.xlsx",
        },
        request_id="hist-import",
    )
    record_audit(
        db, lin.id, "import.commit", "import", None,
        after={
            "filename": "导入.xlsx", "file_format": "xlsx",
            "summary": {"total_rows": 3, "success_rows": 2, "error_count": 1, "created_editions": 1, "added_copies": 1},
            "edition_ids": [e1], "errors": [{"row_number": 3, "message": "ISBN 非法"}],
        },
        request_id="hist-import",
    )
    record_audit(
        db, lin.id, "backup.create", "backup", None,
        after={"filename": "backup-20261217-030000.zip", "kind": "manual", "size_bytes": 123},
        request_id="hist-backup",
    )
    record_audit(
        db, lin.id, "settings.update", "settings", None,
        after={"keys": ["first_build_budget_cny"]}, request_id="hist-settings",
    )
    record_audit(
        db, lin.id, "p0.batch.create", "p0_batch", 1,
        after={"name": "V1.0 P0 真实验证"}, request_id="hist-p0",
    )
    record_audit(
        db, lin.id, "member.create", "user", 99,
        after={"username": "newuser", "display_name": "新成员"}, request_id="hist-member",
    )
    record_audit(
        db, None, "edition.refresh", "edition", e1,
        after={"job_id": 777, "lookup_mode": "search_api"}, request_id="hist-sys",
    )
    # 已删除书目（Edition 行不存在）的审计：全局可回填标题，edition_id 置空
    record_audit(
        db, lin.id, "scan.create", "edition", 987654,
        after={"title": "已删除补录书", "isbn13": "9780000000000", "target_level_code": "F01", "shelf_order": 9},
        request_id="hist-gone",
    )
    db.commit()
    return {
        "lin": lin,
        "zhou": zhou,
        "e1": e1,
        "e2": e2,
        "c1": c1,
        "c2": c2,
        "c_e2": c_e2,
        "ebook": ebook.id,
        "title": current_title,
        "shelf": shelf,
    }


def _items(client, url):
    r = client.get(url)
    assert r.status_code == 200, r.text
    return r.json()


def _all_global(client, **params):
    q = "&".join(f"{k}={v}" for k, v in {"limit": 500, **params}.items())
    return _items(client, f"/api/history?{q}")["items"]


# ---------------------------------------------------------------------------
# 1. 书目历史
# ---------------------------------------------------------------------------
def test_edition_history_scope_actor_labels_summary_details(auth_client, db):
    c = auth_client
    s = _seed_scenario(c, db)
    e1, e2 = s["e1"], s["e2"]

    data = _items(c, f"/api/editions/{e1}/history?limit=200")
    items = data["items"]
    assert data["total"] == len(items) and len(items) >= 20
    # 时间倒序（id 倒序）
    ids = [it["id"] for it in items]
    assert ids == sorted(ids, reverse=True)

    by_action: dict[str, list[dict]] = {}
    for it in items:
        by_action.setdefault(it["action"], []).append(it)

    # 收录：书目、全部复本（含已卖出/已重新上架）、电子书、after.edition_id 关联审计
    expected_actions = {
        "edition.manual_create",
        "edition.edit",
        "edition.key",
        "edition.refresh",
        "edition.cover.upload",  # 未发生，不应出现（下方反断言）
        "copy.add",
        "copy.move",
        "copy.reorder",
        "copy.edit",
        "copy.sell",
        "copy.reshelve",
        "ebook.upload",
        "ebook.status",
        "ebook.delete",
        "scan.undo",
        "scan.p0",
        "scan.create",
        "scan.duplicate",
        "edition.import",
    }
    assert expected_actions - {"edition.cover.upload"} <= set(by_action)
    assert "edition.cover.upload" not in by_action
    # 不收录：其他书目的动作、登录、批次/备份/书架/会话等与本书目无关的审计
    for excluded in (
        "auth.login", "auth.logout", "import.commit", "backup.create", "shelf.create", "shelf.update",
        "level.create", "level.delete", "scan.session.create", "settings.update", "p0.batch.create",
        "member.create",
    ):
        assert excluded not in by_action, excluded
    # E2 的动作不应混入（E2 的 edition.edit 也是 edition.edit，但实体 id 是 e2）
    e2_rows = [it for it in by_action.get("edition.edit", []) if it["entity_id"] == e2]
    assert e2_rows == []
    e1_edits = by_action["edition.edit"]
    assert len(e1_edits) == 1 and e1_edits[0]["entity_id"] == e1

    # 每条返回字段齐全
    required = {"id", "action", "action_label", "actor_id", "actor_name", "created_at", "entity_type", "entity_id", "summary"}
    for it in items:
        assert required <= set(it)
        assert it["summary"] and len(it["summary"]) <= 400
        assert isinstance(it["created_at"], str)
        datetime.fromisoformat(it["created_at"].replace("Z", "+00:00"))
        assert it["actor_name"] in {"小林", "小周", "系统"}

    # action_label 中文映射
    labels = {it["action"]: it["action_label"] for it in items}
    assert labels["scan.create"] == "扫码入库"
    assert labels["scan.undo"] == "撤销上一条扫码"
    assert labels["copy.add"] == "新增复本"
    assert labels["copy.move"] == "移动位置"
    assert labels["copy.reorder"] == "调整层内顺序"
    assert labels["copy.sell"] == "标记已卖出"
    assert labels["copy.reshelve"] == "重新上架"
    assert labels["copy.edit"] == "修改分册标签"
    assert labels["edition.edit"] == "编辑资料"
    assert labels["edition.manual_create"] == "手动入库（无 ISBN）"
    assert labels["edition.key"] == "切换重点标记"
    assert labels["edition.refresh"] == "重新获取资料"
    assert labels["ebook.upload"] == "上传电子书"
    assert labels["ebook.delete"] == "删除电子书"
    assert labels["ebook.status"] == "设置电子版状态"
    assert labels["edition.import"] == "批量导入书目"

    # 操作人：小林 / 小周 / 系统（无 actor）
    assert all(it["actor_name"] == "小林" for it in by_action["copy.move"])
    refresh = by_action["edition.refresh"][0]
    assert refresh["actor_id"] is None and refresh["actor_name"] == "系统"
    assert "重新获取资料" in refresh["summary"] and "#777" in refresh["summary"]
    edit_labels = {it["actor_name"]: it["summary"] for it in by_action["copy.edit"]}
    assert set(edit_labels) == {"小林", "小周"}
    assert "上册" in edit_labels["小林"] and "上册（小周改）" in edit_labels["小周"]

    # 摘要含关键信息
    moves = by_action["copy.move"]
    assert any("F01 移到 F03" in it["summary"] for it in moves), [x["summary"] for x in moves]
    assert any("F03 移到 F01" in it["summary"] for it in moves)
    sell_item = by_action["copy.sell"][0]
    assert "原位置 F01" in sell_item["summary"] and "测试售出" in sell_item["summary"]
    assert "《历史测试书（修订）》" in sell_item["summary"]
    reshelve_item = by_action["copy.reshelve"][0]
    assert "重新上架到 F02" in reshelve_item["summary"]
    reorder_item = by_action["copy.reorder"][0]
    assert "上移" in reorder_item["summary"] and "第 2 位 → 第 1 位" in reorder_item["summary"]
    key_item = by_action["edition.key"][0]
    assert "标记为重点" in key_item["summary"]
    manual_item = by_action["edition.manual_create"][0]
    assert "手动入库（无 ISBN）到 F01" in manual_item["summary"]
    upload_item = by_action["ebook.upload"][0]
    assert "历史测试书.pdf" in upload_item["summary"] and "PDF" in upload_item["summary"]
    del_item = by_action["ebook.delete"][0]
    assert "删除电子书" in del_item["summary"] and "历史测试书.pdf" in del_item["summary"]
    status_item = by_action["ebook.status"][0]
    assert "已有电子版" in status_item["summary"]
    imp_item = by_action["edition.import"][0]
    assert "新建书目" in imp_item["summary"] and "第 2 行" in imp_item["summary"]

    # details 可选字段：before/after 快照
    move_item = next(it for it in moves if it["id"] == max(x["id"] for x in moves))
    assert "details" in move_item and "after" in move_item["details"]
    assert move_item["details"]["after"]["to_level"] in {"F01", "F03"}
    assert "before" in move_item["details"]
    sell_details = sell_item["details"]
    assert sell_details["after"]["last_location_code"] == "F01" and sell_details["after"]["note"] == "测试售出"
    upload_details = upload_item["details"]
    assert upload_details["after"]["edition_id"] == e1 and upload_details["after"]["filename"] == "历史测试书.pdf"

    # limit：total 不变，items 截断
    short = _items(c, f"/api/editions/{e1}/history?limit=3")
    assert len(short["items"]) == 3 and short["total"] == data["total"]
    assert [it["id"] for it in short["items"]] == ids[:3]

    # 404 / 401 / 参数校验
    assert c.get("/api/editions/999999/history").status_code == 404
    assert c.get(f"/api/editions/{e1}/history?limit=0").status_code == 422
    assert c.get(f"/api/editions/{e1}/history?limit=501").status_code == 422


# ---------------------------------------------------------------------------
# 2. 全局历史：类别 / 精确 / 多值 / 通配 / 其他 / 中文别名
# ---------------------------------------------------------------------------
def test_global_history_action_filters_and_categories(auth_client, db):
    c = auth_client
    s = _seed_scenario(c, db)
    e1, e2 = s["e1"], s["e2"]

    all_items = _all_global(c)
    actions_all = [it["action"] for it in all_items]
    ids_all = [it["id"] for it in all_items]
    assert ids_all == sorted(ids_all, reverse=True)
    # 排除登录事件
    assert all(not a.startswith("auth.") for a in actions_all)
    # 包含各类真实动作与跨任务审计
    for a in (
        "shelf.create", "shelf.update", "level.create", "level.delete",
        "edition.manual_create", "edition.edit", "edition.key", "edition.refresh",
        "copy.add", "copy.move", "copy.reorder", "copy.edit", "copy.sell", "copy.reshelve",
        "ebook.upload", "ebook.status", "ebook.delete",
        "import.commit", "edition.import", "backup.create",
        "scan.create", "scan.duplicate", "scan.p0", "scan.undo", "scan.session.create",
        "p0.batch.create", "settings.update", "member.create",
    ):
        assert a in actions_all, a

    # 每条字段齐全 + 摘要/标签
    required = {"id", "action", "action_label", "actor_name", "created_at", "edition_id", "edition_title", "entity_type", "entity_id", "summary"}
    for it in all_items:
        assert required <= set(it)
        assert it["summary"] and it["action_label"]
        assert it["actor_name"] in {"小林", "小周", "系统"}

    # edition_id/edition_title 解析
    ed_edit = next(it for it in all_items if it["action"] == "edition.edit" and it["entity_id"] == e1)
    assert ed_edit["edition_id"] == e1 and ed_edit["edition_title"] == "历史测试书（修订）"
    copy_sells = [it for it in all_items if it["action"] == "copy.sell"]
    assert {it["edition_id"] for it in copy_sells} == {e1, e2}
    assert {it["edition_title"] for it in copy_sells} == {"历史测试书（修订）", "另一本书（改）"}
    e2_sell = next(it for it in copy_sells if it["edition_id"] == e2)
    assert "另一本书（改）" in e2_sell["summary"]
    # 已卖出复本仍能解析到书目
    e1_sell = next(it for it in copy_sells if it["edition_id"] == e1)
    assert e1_sell["entity_type"] == "copy" and e1_sell["edition_title"] == "历史测试书（修订）"
    # ebook / edition.import
    up = next(it for it in all_items if it["action"] == "ebook.upload")
    assert up["edition_id"] == e1 and up["edition_title"] == "历史测试书（修订）"
    imp_ed = next(it for it in all_items if it["action"] == "edition.import")
    assert imp_ed["edition_id"] == e1 and "新建书目" in imp_ed["summary"]
    # import.commit / backup.create：无单一书目
    imp_commit = next(it for it in all_items if it["action"] == "import.commit")
    assert imp_commit["edition_id"] is None and imp_commit["edition_title"] is None
    assert imp_commit["action_label"] == "批量导入"
    assert "成功 2 行" in imp_commit["summary"] and "错误 1 行" in imp_commit["summary"]
    assert "导入.xlsx" in imp_commit["summary"]
    backup = next(it for it in all_items if it["action"] == "backup.create")
    assert backup["edition_id"] is None and backup["action_label"] == "创建备份"
    assert "backup-20261217-030000.zip" in backup["summary"] and "手动" in backup["summary"]
    # 书架/层
    shelf_upd = next(it for it in all_items if it["action"] == "shelf.update")
    assert shelf_upd["edition_id"] is None
    assert "F 号书架 → 历史测试架" in shelf_upd["summary"]
    level_del = next(it for it in all_items if it["action"] == "level.delete")
    assert "书架 F 删除层 F04" in level_del["summary"] and "1 层重编号" in level_del["summary"]
    # 系统操作人
    sys_item = next(it for it in all_items if it["action"] == "edition.refresh")
    assert sys_item["actor_name"] == "系统"
    # 小周操作人
    zhou_edit = next(it for it in all_items if it["action"] == "copy.edit" and it["actor_name"] == "小周")
    assert "上册（小周改）" in zhou_edit["summary"]
    # 已删除书目兜底：edition_id=None，标题/摘要来自审计快照
    gone = next(it for it in all_items if it["action"] == "scan.create" and it["edition_id"] is None)
    assert gone["edition_title"] == "已删除补录书"
    assert "已删除补录书" in gone["summary"] and "扫码入库" in gone["summary"]

    def filtered(**params):
        return _all_global(c, **params)

    # 精确 action
    only_sell = filtered(action="copy.sell")
    assert {it["action"] for it in only_sell} == {"copy.sell"} and len(only_sell) == 2
    # 多值（逗号）
    multi = filtered(action="copy.sell,copy.reshelve")
    assert {it["action"] for it in multi} == {"copy.sell", "copy.reshelve"}
    # 前缀通配
    copy_all = filtered(action="copy.*")
    assert {it["action"] for it in copy_all} == {
        "copy.add", "copy.move", "copy.reorder", "copy.sell", "copy.reshelve", "copy.edit",
    }
    assert len(copy_all) == len([a for a in actions_all if a.startswith("copy.")])
    # 类别键
    assert {it["action"] for it in filtered(action="move")} == {"copy.move"}
    assert {it["action"] for it in filtered(action="reorder")} == {"copy.reorder"}
    assert {it["action"] for it in filtered(action="reshelve")} == {"copy.reshelve"}
    assert {it["action"] for it in filtered(action="sell")} == {"copy.sell"}

    scan_actions = {it["action"] for it in filtered(action="scan")}
    assert scan_actions == {"scan.create", "scan.duplicate", "scan.p0", "scan.undo", "copy.add"}
    assert "scan.session.create" not in scan_actions and "scan.p0.duplicate" not in scan_actions

    edit_actions = {it["action"] for it in filtered(action="edit")}
    assert {"edition.edit", "edition.manual_create", "edition.key", "edition.refresh", "copy.edit"} <= edit_actions
    assert "copy.move" not in edit_actions and "copy.sell" not in edit_actions
    ebook_actions = {it["action"] for it in filtered(action="ebook")}
    assert ebook_actions == {"ebook.upload", "ebook.status", "ebook.delete"}
    import_actions = {it["action"] for it in filtered(action="import")}
    assert import_actions == {"import.commit", "edition.import"}
    shelf_actions = {it["action"] for it in filtered(action="shelf")}
    assert shelf_actions == {"shelf.create", "shelf.update", "level.create", "level.delete"}
    backup_actions = {it["action"] for it in filtered(action="backup")}
    assert backup_actions == {"backup.create"}

    # other = 不属于任何类别的其余动作（不含 auth.*）
    other_actions = {it["action"] for it in filtered(action="other")}
    assert {"scan.session.create", "p0.batch.create", "settings.update", "member.create"} <= other_actions
    assert "edition.refresh" not in other_actions  # refresh 属于 edit 类别
    assert other_actions.isdisjoint({"copy.move", "copy.sell", "edition.edit", "scan.create", "ebook.upload", "import.commit", "shelf.create", "backup.create", "edition.refresh"})
    # 全部 = 不传 = all = 全部
    assert [it["id"] for it in filtered(action="all")] == ids_all
    assert [it["id"] for it in filtered(action="全部")] == ids_all
    assert [it["id"] for it in filtered(action="")] == ids_all
    # 中文别名
    assert {it["action"] for it in filtered(action="卖出")} == {"copy.sell"}
    assert {it["action"] for it in filtered(action="入库")} == scan_actions
    assert {it["action"] for it in filtered(action="编辑")} == edit_actions
    assert {it["action"] for it in filtered(action="其他")} == other_actions
    # 组合：类别 + 精确
    combo = {it["action"] for it in filtered(action="backup,copy.reshelve")}
    assert combo == {"backup.create", "copy.reshelve"}
    # 未知 action → 空
    assert filtered(action="no.such.action") == []


# ---------------------------------------------------------------------------
# 3. 全局历史：before_id 游标、limit、鉴权与错误
# ---------------------------------------------------------------------------
def test_global_history_cursor_limit_and_auth(auth_client, db, client):
    c = auth_client
    s = _seed_scenario(c, db)
    e1 = s["e1"]

    all_items = _all_global(c)
    all_ids = [it["id"] for it in all_items]
    assert len(all_ids) >= 25

    # 分页游标：limit=5，逐页取完
    page1 = _items(c, "/api/history?limit=5")["items"]
    assert [it["id"] for it in page1] == all_ids[:5]
    page2 = _items(c, f"/api/history?limit=5&before_id={page1[-1]['id']}")["items"]
    assert [it["id"] for it in page2] == all_ids[5:10]
    assert all(it["id"] < page1[-1]["id"] for it in page2)
    # 不重不漏取完整
    seen: list[int] = []
    cursor = None
    for _ in range(20):
        url = "/api/history?limit=7" + (f"&before_id={cursor}" if cursor else "")
        batch = _items(c, url)["items"]
        if not batch:
            break
        seen.extend(it["id"] for it in batch)
        cursor = batch[-1]["id"]
    assert seen == all_ids

    # 游标 + action 过滤
    sells = _all_global(c, action="copy.sell")
    sell_ids = [it["id"] for it in sells]
    assert len(sell_ids) == 2
    first = _items(c, f"/api/history?limit=1&action=copy.sell")["items"]
    assert [it["id"] for it in first] == [sell_ids[0]]
    second = _items(c, f"/api/history?limit=1&action=copy.sell&before_id={sell_ids[0]}")["items"]
    assert [it["id"] for it in second] == [sell_ids[1]]
    assert _items(c, f"/api/history?limit=10&action=copy.sell&before_id={sell_ids[1]}")["items"] == []

    # before_id 边界
    assert _items(c, f"/api/history?before_id={all_ids[-1]}")["items"] == []
    assert _items(c, "/api/history?before_id=1")["items"] == []

    # limit 校验（默认 100；1..500）
    assert c.get("/api/history?limit=0").status_code == 422
    assert c.get("/api/history?limit=501").status_code == 422
    assert c.get("/api/history?before_id=0").status_code == 422
    assert c.get("/api/history?before_id=abc").status_code == 422
    default_items = _items(c, "/api/history")["items"]
    assert len(default_items) == min(100, len(all_ids))
    # limit 夹取：只返回前 2 条
    assert [it["id"] for it in _items(c, "/api/history?limit=2")["items"]] == all_ids[:2]

    # 书目历史 404 / 参数校验
    assert c.get("/api/editions/999999/history").status_code == 404
    assert c.get(f"/api/editions/{e1}/history?limit=0").status_code == 422
    assert c.get(f"/api/editions/{e1}/history?limit=501").status_code == 422

    # 未登录：401（新 client 未登录，不带 Cookie）
    anon = client
    # auth_client 与 client 是同一个对象；先退出登录再验证 401
    r = anon.post("/api/auth/logout", headers=CSRF)
    assert r.status_code == 200
    assert anon.get("/api/history").status_code == 401
    assert anon.get(f"/api/editions/{e1}/history").status_code == 401
    assert anon.get("/api/editions").status_code == 401
