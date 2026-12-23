"""A01 入库验证（shelf 模式）：按书架顺序、不分类、样本=该层全部唯一书目。"""
from __future__ import annotations

from datetime import timedelta

from sqlalchemy import select

from app.constants import COPY_ON_SHELF, INFO_COMPLETE, JOB_SUCCEEDED
from app.db import utcnow
from app.models import AiUsage, Copy, Edition, Job, P0Batch, User
from app.services.p0 import (
    compute_conclusion,
    compute_metrics,
    compute_types,
    get_batch_detail,
    sync_shelf_validation_batch,
)
from tests.conftest import CSRF


def shelf_items(n=36, *, correct=True, wrong_auto=True, pending_last=False, cost=0.03, intervention=False):
    items = []
    for i in range(n):
        item = {
            "sample_type": "shelf_A01",
            "correct_version": True,
            "auto_filled": True,
            "auto_completed": True,
            "intervention_required": intervention and i < 3,
            "status": "verified",
            "cost_estimate": cost,
            "duration_ms": 6000,
            "evidence_ok": True,
            "core_sources_ok": True,
            "cover_obtained": True,
            "toc_obtained": True,
            "info_status": "complete",
            "error": None,
        }
        if pending_last and i == n - 1:
            item.update(
                {
                    "correct_version": None,
                    "status": "pending",
                    "auto_completed": False,
                    "auto_filled": False,
                    "intervention_required": True,
                    "info_status": "querying",
                    "duration_ms": None,
                }
            )
        items.append(item)
    if not correct:
        items[0]["correct_version"] = False
        items[0]["auto_filled"] = wrong_auto
    return items


def evaluate_shelf(items):
    types = compute_types(items, mode="shelf", shelf_level_code="A01")
    target = len(items)
    metrics = compute_metrics(items, types, mode="shelf", target_total=target)
    conclusion = compute_conclusion(
        metrics, mode="shelf", target_total=target, shelf_level_code="A01"
    )
    return types, metrics, conclusion


def test_shelf_metrics_use_actual_count_not_50():
    items = shelf_items(36, cost=0.03)
    types, m, c = evaluate_shelf(items)
    assert len(types) == 1
    assert types[0]["label"] == "A01 入库验证"
    assert types[0]["target"] == 36
    assert "7 类" not in c["summary"]
    assert "36" in c["summary"]
    assert m["categories_complete"] is True
    assert m["target_total"] == 36
    assert m["correct_version_rate"] == 1.0
    assert m["intervention_rate"] == 0.0
    assert c["eligible"] is True and c["status"] == "pass"
    assert c["isbn_api"] == "not_needed"


def test_shelf_wrong_auto_and_intervention_fail():
    _, m, c = evaluate_shelf(shelf_items(40, correct=False, wrong_auto=True))
    assert m["wrong_auto_accepted_count"] == 1
    assert c["eligible"] is True and c["status"] == "fail"
    assert c["isbn_api"] == "optimize_first"
    _, m2, c2 = evaluate_shelf(shelf_items(20, intervention=True))
    assert m2["intervention_count"] == 3
    assert m2["intervention_rate"] == 0.15
    assert c2["status"] == "fail"


def test_shelf_in_progress_until_all_verified():
    _, m, c = evaluate_shelf(shelf_items(40, pending_last=True))
    assert m["categories_complete"] is False
    assert m["verified_count"] == 39
    assert c["eligible"] is False and c["status"] == "in_progress"
    assert c["isbn_api"] == "undecided"
    assert "39/40" in c["summary"]


def _make_edition(db, user, isbn, title, order, *, copy_order_extra=None):
    ed = Edition(
        isbn13=isbn,
        raw_isbn=isbn,
        title=title,
        edition_statement="第1版",
        publisher="测试出版社",
        publish_date="2024-01",
        info_status=INFO_COMPLETE,
        auto_filled=True,
        sources_json=[
            {"field": "title", "url": f"https://example.org/{isbn}", "source_type": "authoritative_bibliography", "quote": title},
            {"field": "authors", "url": f"https://example.org/{isbn}", "source_type": "authoritative_bibliography", "quote": "测试作者"},
            {"field": "publisher", "url": f"https://example.org/{isbn}", "source_type": "authoritative_bibliography", "quote": "测试出版社"},
        ],
        search_evidence_json=[
            {"url": f"https://example.org/{isbn}", "title": title, "source_type": "authoritative_bibliography"}
        ],
        last_fetched_at=utcnow(),
        version=2,
    )
    db.add(ed)
    db.flush()
    now = utcnow()
    job = Job(
        type="lookup",
        status=JOB_SUCCEEDED,
        target_type="edition",
        target_id=ed.id,
        payload_json={"isbn13": isbn},
        attempts=1,
        max_attempts=3,
        run_after=now,
        started_at=now - timedelta(seconds=6),
        finished_at=now,
        result_json={"info_status": INFO_COMPLETE},
        created_by=user.id,
    )
    db.add(job)
    db.flush()
    db.add(
        AiUsage(
            job_id=job.id,
            edition_id=ed.id,
            provider="deepseek",
            model="deepseek-flash",
            purpose="lookup_extract",
            budget_bucket="first_build",
            input_tokens=8000,
            output_tokens=2000,
            cost_estimate=0.03,
        )
    )
    db.add(
        Copy(
            edition_id=ed.id,
            status=COPY_ON_SHELF,
            shelf_level_code="A01",
            shelf_order=order,
            created_by=user.id,
        )
    )
    if copy_order_extra is not None:
        db.add(
            Copy(
                edition_id=ed.id,
                status=COPY_ON_SHELF,
                shelf_level_code="A01",
                shelf_order=copy_order_extra,
                created_by=user.id,
            )
        )
    db.flush()
    return ed, job


def test_shelf_sync_from_a01_preserves_order_and_recomputes(auth_client, db):
    """按 A01 实体册顺序生成验证样本；复本去重；新增入库可再次同步；验证后给出结论。"""
    user = db.scalar(select(User).where(User.username == "lin"))
    assert user is not None
    ed1, _ = _make_edition(db, user, "9787117363310", "测试书一", 1, copy_order_extra=4)
    ed2, _ = _make_edition(db, user, "9787567919358", "测试书二", 2)
    ed3, _ = _make_edition(db, user, "9787117221627", "测试书三", 3)
    db.commit()

    batch, info = sync_shelf_validation_batch(db, "A01", user)
    db.commit()
    assert info["created"] is True
    assert info["copies"] == 4 and info["unique_editions"] == 3 and info["new_samples"] == 3
    assert batch.note == "shelf_level=A01"
    # 旧 7 类批次归档
    old = db.get(P0Batch, 1)
    assert old is not None and old.status == "archived"

    detail = get_batch_detail(db, batch.id)
    assert detail["mode"] == "shelf"
    assert detail["shelf_level_code"] == "A01"
    assert detail["target_total"] == 3
    assert detail["shelf_copies_count"] == 4
    assert [s["isbn13"] for s in detail["samples"]] == [
        "9787117363310",
        "9787567919358",
        "9787117221627",
    ]
    assert all(s["sample_type"] == "shelf_A01" and s["sample_type_label"] == "A01 入库验证" for s in detail["samples"])
    assert detail["counts"]["total_scanned"] == 3
    assert detail["conclusion"]["status"] == "in_progress"
    assert "3 本" in detail["conclusion"]["summary"]

    # 逐本核对版本正确（自动完善 -> 默认不需人工干预）
    for s in detail["samples"]:
        r = auth_client.patch(
            f"/api/p0/samples/{s['id']}",
            json={"correct_version": True},
            headers=CSRF,
        )
        assert r.status_code == 200, r.text
    passed = auth_client.get(f"/api/p0/batches/{batch.id}")
    assert passed.status_code == 200
    d = passed.json()
    assert d["conclusion"]["status"] == "pass"
    assert d["conclusion"]["isbn_api"] == "not_needed"
    assert d["batch"]["status"] == "completed"
    assert d["samples"][0]["sample_type_label"] == "A01 入库验证"
    assert "A01" in d["conclusion"]["summary"] and "3 本" in d["conclusion"]["summary"]

    # meta 按实际样本量给 target_total（不是 50）
    meta = auth_client.get("/api/meta").json()
    assert meta["p0"]["active_batch"]["mode"] == "shelf"
    assert meta["p0"]["active_batch"]["target_total"] == 3
    assert meta["p0"]["active_batch"]["shelf_level_code"] == "A01"

    # 追加一本 A01 新书后同步：只新增样本、顺序追加、批次回到进行中
    ed4, _ = _make_edition(db, user, "9787117289436", "测试书四", 5)
    db.commit()
    r = auth_client.post(f"/api/p0/batches/{batch.id}/sync-shelf", headers=CSRF)
    assert r.status_code == 200, r.text
    d2 = r.json()
    assert d2["sync"]["new_samples"] == 1
    assert d2["target_total"] == 4
    assert d2["batch"]["status"] == "active"
    assert d2["conclusion"]["status"] == "in_progress"
    assert [s["isbn13"] for s in d2["samples"]] == [
        "9787117363310",
        "9787567919358",
        "9787117221627",
        "9787117289436",
    ]
    assert d2["samples"][-1]["id"] > d2["samples"][0]["id"]

    # shelf 批次不允许走 P0 扫码/手动添加
    r = auth_client.post(
        "/api/scan/sessions",
        json={"mode": "p0", "p0_batch_id": batch.id, "target_level_code": None, "device_id": "pytest"},
        headers=CSRF,
    )
    assert r.status_code == 422 and "连续录入" in r.text
    r = auth_client.post(
        f"/api/p0/batches/{batch.id}/samples",
        json={"isbn": "9787117221627", "sample_type": "general_management"},
        headers=CSRF,
    )
    assert r.status_code == 422 and "不支持手动添加" in r.text

    # 删除一个未核对样本后，目标数随实际样本变化（不会卡在旧的 50）
    sid = d2["samples"][-1]["id"]
    r = auth_client.delete(f"/api/p0/samples/{sid}", headers=CSRF)
    assert r.status_code == 200
    d3 = auth_client.get(f"/api/p0/batches/{batch.id}").json()
    assert d3["target_total"] == 3
    assert d3["counts"]["total_scanned"] == 3


def test_completed_batch_is_frozen_from_later_edits(auth_client, db):
    """P0 验收完成后批次冻结：后续完善书目资料不再改写已完成批次的干预/样本记录。"""
    user = db.scalar(select(User).where(User.username == "lin"))
    ed, _ = _make_edition(db, user, "9787117363310", "测试书一", 1)
    db.commit()
    batch, _ = sync_shelf_validation_batch(db, "A01", user)
    db.commit()
    detail = get_batch_detail(db, batch.id)
    sample = detail["samples"][0]
    assert sample["intervention_required"] is False

    r = auth_client.patch(
        f"/api/p0/samples/{sample['id']}",
        json={"correct_version": True},
        headers=CSRF,
    )
    assert r.status_code == 200, r.text
    completed = auth_client.get(f"/api/p0/batches/{batch.id}").json()
    assert completed["batch"]["status"] == "completed"
    before = next(s for s in completed["samples"] if s["id"] == sample["id"])
    assert before["intervention_required"] is False

    # 验收后人工编辑书目：进行中批次会记干预，但已完成批次保持不变
    current = db.get(Edition, ed.id)
    db.refresh(current)
    r = auth_client.patch(
        f"/api/editions/{ed.id}",
        json={"title": "验收后修订书名", "version": current.version},
        headers=CSRF,
    )
    assert r.status_code == 200, r.text
    after = auth_client.get(f"/api/p0/batches/{batch.id}").json()
    frozen = next(s for s in after["samples"] if s["id"] == sample["id"])
    assert frozen["intervention_required"] is False
    assert frozen["intervention_override"] is None
    assert frozen["correct_version"] is True

    # 重新获取资料的重置/修前快照同样不触碰已完成批次
    from app.services.p0 import reset_samples_for_refresh, snapshot_linked_samples

    reset_samples_for_refresh(db, ed.id, 99999)
    snapshot_linked_samples(db, ed.id)
    db.commit()
    final = get_batch_detail(db, batch.id)
    still = next(s for s in final["samples"] if s["id"] == sample["id"])
    assert still["job_id"] == before["job_id"]
    assert still["intervention_required"] is False


def test_shelf_sync_marks_preexisting_manual_edit_as_intervention(auth_client, db):
    """入库阶段人工改过字段的书：默认计入干预并留痕，核对时可人工确认/恢复自动。"""
    user = db.scalar(select(User).where(User.username == "lin"))
    ed, _ = _make_edition(db, user, "9787117363310", "测试书一", 1)
    ed.manual_fields_json = ["edition_statement"]
    ed.edition_statement = "第3版"
    db.commit()
    batch, _ = sync_shelf_validation_batch(db, "A01", user)
    db.commit()
    detail = get_batch_detail(db, batch.id)
    s = detail["samples"][0]
    assert s["intervention_required"] is True
    assert s["intervention_override"] is True
    assert "入库阶段" in (s["verification_note"] or "")
    # 核对版本正确 -> 仍因人工修改计入干预，结论未达人工干预阈值（1/1）
    r = auth_client.patch(
        f"/api/p0/samples/{s['id']}",
        json={"correct_version": True},
        headers=CSRF,
    )
    assert r.status_code == 200, r.text
    d = auth_client.get(f"/api/p0/batches/{batch.id}").json()
    assert d["metrics"]["intervention_rate"] == 1.0
    assert d["conclusion"]["status"] == "fail"
    # 成员核对后认为无需额外干预 -> 关闭开关后通过
    r = auth_client.patch(
        f"/api/p0/samples/{s['id']}",
        json={"intervention_required": False, "verification_note": "入库阶段修正，无额外处理"},
        headers=CSRF,
    )
    assert r.status_code == 200, r.text
    d2 = auth_client.get(f"/api/p0/batches/{batch.id}").json()
    assert d2["metrics"]["intervention_rate"] == 0.0
    assert d2["conclusion"]["status"] == "pass"
