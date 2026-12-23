from __future__ import annotations

import time
import uuid
from datetime import timedelta

from sqlalchemy import func, select

from app.constants import (
    INFO_COMPLETE,
    INFO_NEEDS_REVIEW,
    INFO_PENDING,
    INFO_QUERYING,
    JOB_CANCELED,
    JOB_FAILED,
    JOB_NEEDS_REVIEW,
    JOB_QUEUED,
    JOB_SUCCEEDED,
)
from app.db import SessionLocal, utcnow
from app.models import (
    AiUsage,
    Contributor,
    Copy,
    Edition,
    EditionContributor,
    Job,
    LookupResult,
    P0Sample,
    ScanEntry,
    Tag,
)
from tests.conftest import CSRF, login


def new_session(client, mode="continuous", target="A01", p0_batch_id=None):
    body = {"mode": mode, "target_level_code": target, "device_id": "pytest"}
    if p0_batch_id is not None:
        body["p0_batch_id"] = p0_batch_id
        body["target_level_code"] = None
    r = client.post("/api/scan/sessions", json=body, headers=CSRF)
    assert r.status_code == 200, r.text
    return r.json()["session"]["id"]


def scan(client, session_id, barcode, sample_type=None, client_uuid=None):
    body = {
        "session_id": session_id,
        "client_uuid": client_uuid or str(uuid.uuid4()),
        "raw_barcode": barcode,
    }
    if sample_type:
        body["p0_sample_type"] = sample_type
    return client.post("/api/scan/entries", json=body, headers=CSRF)


def complete_lookup(edition_id: int, job_id: int, *, info_status=INFO_COMPLETE, job_status=JOB_SUCCEEDED, facts=True, cost=0.026):
    """模拟 worker 完成查询：写 edition / job / lookup_result / ai_usage。"""
    with SessionLocal() as s:
        edition = s.get(Edition, edition_id)
        job = s.get(Job, job_id)
        assert edition is not None and job is not None
        now = utcnow()
        job.status = job_status
        job.attempts = 1
        job.started_at = now - timedelta(seconds=8)
        job.finished_at = now
        job.result_json = {
            "info_status": info_status,
            "match_status": "matched" if facts else "not_found",
            "cost_estimate": cost,
            "duration_ms": 8000,
        }
        edition.info_status = info_status
        edition.last_fetched_at = now
        edition.version += 1
        if facts:
            edition.title = "医院评审与认证"
            edition.edition_statement = "第1版"
            edition.publisher = "中国协和医科大学出版社"
            edition.publish_date = "2022-07"
            edition.language = "zh-CN"
            edition.description = "医院评审与认证相关教材。"
            edition.auto_filled = True
            edition.sources_json = [
                {"field": "title", "url": "https://example.org/book", "source_type": "bookseller", "retrieved_at": now.isoformat(), "quote": "医院评审与认证"},
                {"field": "authors", "url": "https://example.org/book", "source_type": "bookseller", "retrieved_at": now.isoformat(), "quote": "刘庭芳 马丽平"},
                {"field": "publisher", "url": "https://example.org/book", "source_type": "bookseller", "retrieved_at": now.isoformat(), "quote": "中国协和医科大学出版社"},
            ]
            edition.search_evidence_json = [
                {"url": "https://example.org/book", "title": "医院评审与认证", "source_type": "bookseller", "supports": ["title", "authors", "publisher"]}
            ]
            edition.missing_fields_json = ["subtitle", "original_title", "binding", "pages", "price", "set_name", "volume_label", "volume_index", "volume_total", "cover_url", "author_bio", "toc"]
            names = [("刘庭芳", "主编"), ("马丽平", "主编")]
            for idx, (name, role) in enumerate(names):
                c = s.scalar(select(Contributor).where(Contributor.normalized_name == name.lower()))
                if c is None:
                    c = Contributor(name=name, normalized_name=name.lower())
                    s.add(c)
                    s.flush()
                s.add(EditionContributor(edition_id=edition.id, contributor_id=c.id, role=role, sort_order=idx))
        else:
            edition.info_status = INFO_NEEDS_REVIEW if info_status == INFO_NEEDS_REVIEW else info_status
        s.add(
            AiUsage(
                job_id=job_id,
                edition_id=edition_id,
                provider="deepseek",
                model="deepseek-flash",
                purpose="lookup_extract",
                budget_bucket="first_build",
                input_tokens=7000,
                output_tokens=1500,
                cached_tokens=0,
                search_requests=0,
                cost_estimate=cost,
                price_snapshot_json={"tier": "peak"},
            )
        )
        s.add(
            LookupResult(
                edition_id=edition_id,
                job_id=job_id,
                isbn13=edition.isbn13,
                provider="deepseek",
                model="deepseek-flash",
                mode="search_api",
                prompt_version="test",
                status="succeeded" if job_status == JOB_SUCCEEDED else job_status,
                sources_json=edition.sources_json,
                cost_estimate=cost,
                duration_ms=8000,
            )
        )
        s.commit()


# ---------------------------------------------------------------------------
# 认证
# ---------------------------------------------------------------------------
def test_auth_csrf_and_session(client):
    assert client.get("/api/editions").status_code == 401
    assert client.post("/api/auth/login", json={"username": "lin", "password": "test-password-2026"}).status_code == 403
    r = login(client)
    assert r.status_code == 200
    assert r.json()["user"]["display_name"] == "小林"
    assert client.get("/api/auth/me").json()["user"]["username"] == "lin"
    r = client.post("/api/auth/logout", headers=CSRF)
    assert r.status_code == 200
    assert client.get("/api/auth/me").status_code == 401


def test_login_rate_limit_and_bad_password(client):
    for _ in range(5):
        r = login(client, password="wrong-password")
        assert r.status_code == 401
        assert r.json()["code"] == "INVALID_CREDENTIALS"
    r = login(client)  # 第 6 次即使密码正确也被限流
    assert r.status_code == 429
    assert r.json()["code"] == "LOGIN_RATE_LIMITED"


def test_change_password(auth_client):
    r = auth_client.post(
        "/api/auth/change-password",
        json={"current_password": "wrong", "new_password": "newpassword123"},
        headers=CSRF,
    )
    assert r.status_code == 400
    r = auth_client.post(
        "/api/auth/change-password",
        json={"current_password": "test-password-2026", "new_password": "newpassword123"},
        headers=CSRF,
    )
    assert r.status_code == 200
    assert auth_client.get("/api/auth/me").status_code == 200
    # 旧密码失效（新客户端）
    from fastapi.testclient import TestClient
    from app.main import app

    c2 = TestClient(app)
    assert login(c2, password="test-password-2026").status_code == 401
    assert login(c2, password="newpassword123").status_code == 200


# ---------------------------------------------------------------------------
# 连续录入 / 查重 / 复本
# ---------------------------------------------------------------------------
def test_continuous_scan_duplicate_copy_and_finish(auth_client):
    c = auth_client
    sid = new_session(c, "continuous", "A01")
    r = scan(c, sid, "9787117363310")
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["action"] == "created" and data["duplicate"] is False
    assert data["entry"]["result"] == "created"
    assert data["edition"]["info_status"] == "querying"
    assert data["copy"]["status"] == "on_shelf"
    assert data["copy"]["shelf_order"] == 1
    assert data["copy"]["location_label"] == "A 架第 1 层，左起第 1 本"
    assert data["job"]["status"] == "queued"
    eid = data["edition"]["id"]

    # 重复扫描：不新增复本、不新建任务，返回重复面板数据
    r = scan(c, sid, "9787117363310")
    dup = r.json()
    assert r.status_code == 200
    assert dup["action"] == "duplicate" and dup["duplicate"] is True
    assert dup["copy"] is None
    assert dup["edition"]["id"] == eid
    assert dup["edition"]["on_shelf_count"] == 1

    # 新增复本
    r = c.post(
        f"/api/editions/{eid}/copies",
        json={"client_uuid": str(uuid.uuid4()), "shelf_level_code": "A01"},
        headers=CSRF,
    )
    assert r.status_code == 200, r.text
    assert r.json()["copy"]["shelf_order"] == 2
    assert r.json()["edition"]["on_shelf_count"] == 2

    # 本地查重
    chk = c.get("/api/scan/check", params={"isbn": "978-7-117-36331-0"}).json()
    assert chk["valid"] and chk["exists"]
    assert chk["on_shelf_count"] == 2
    assert chk["message"] == "已收藏此版本"

    # 书架与列表
    shelves = c.get("/api/shelves").json()
    a01 = next(lv for s in shelves["items"] if s["code"] == "A" for lv in s["levels"] if lv["code"] == "A01")
    assert a01["book_count"] == 2
    lv = c.get("/api/shelves/levels/A01").json()
    assert lv["book_count"] == 2 and lv["books"][0]["shelf_order"] == 1
    lib = c.get("/api/editions", params={"filter": "on_shelf"}).json()
    assert lib["total"] == 1 and lib["items"][0]["location"] == "A01"

    # 封存后不可再提交/撤销
    r = c.post(f"/api/scan/sessions/{sid}/finish", headers=CSRF)
    assert r.status_code == 200 and r.json()["summary"]["scanned_count"] == 2
    r = scan(c, sid, "9787567919358")
    assert r.status_code == 409 and r.json()["code"] == "SESSION_CLOSED"
    r = c.post(f"/api/scan/sessions/{sid}/undo", headers=CSRF)
    assert r.status_code == 409 and r.json()["code"] == "UNDO_NOT_AVAILABLE"


def test_idempotent_scan_entry(auth_client):
    c = auth_client
    sid = new_session(c, "add", "B01")
    cid = str(uuid.uuid4())
    r1 = scan(c, sid, "9787567919358", client_uuid=cid)
    r2 = scan(c, sid, "9787567919358", client_uuid=cid)
    assert r1.status_code == 200 and r2.status_code == 200
    assert r1.json()["entry"]["id"] == r2.json()["entry"]["id"]
    assert r1.json()["edition"]["id"] == r2.json()["edition"]["id"]
    with SessionLocal() as s:
        assert s.scalar(select(func.count(Edition.id))) == 1
        assert s.scalar(select(func.count(Copy.id))) == 1
        assert s.scalar(select(func.count(Job.id))) == 1


def test_invalid_isbn_creates_nothing(auth_client):
    c = auth_client
    sid = new_session(c, "continuous", "A02")
    r = scan(c, sid, "9787117363311")
    assert r.status_code == 422
    assert r.json()["code"] == "INVALID_ISBN"
    r = scan(c, sid, "6901234567892")
    assert r.status_code == 422
    with SessionLocal() as s:
        assert s.scalar(select(func.count(Edition.id))) == 0
        assert s.scalar(select(func.count(ScanEntry.id))) == 0
        assert s.scalar(select(func.count(Job.id))) == 0


def test_undo_last_created_entry(auth_client):
    c = auth_client
    sid = new_session(c, "continuous", "C01")
    r = scan(c, sid, "9787117363310")
    assert r.status_code == 200
    job_id = r.json()["job"]["id"]
    eid = r.json()["edition"]["id"]
    r = c.post(f"/api/scan/sessions/{sid}/undo", headers=CSRF)
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True
    with SessionLocal() as s:
        assert s.scalar(select(func.count(Edition.id))) == 0
        assert s.scalar(select(func.count(Copy.id))) == 0
        assert s.scalar(select(func.count(ScanEntry.id))) == 0
        job = s.get(Job, job_id)
        assert job.status == JOB_CANCELED
    assert c.get(f"/api/editions/{eid}").status_code == 404
    lv = c.get("/api/shelves/levels/C01").json()
    assert lv["book_count"] == 0


def test_undo_not_available_when_job_started(auth_client):
    c = auth_client
    sid = new_session(c, "continuous", "D01")
    r = scan(c, sid, "9787117363310")
    job_id = r.json()["job"]["id"]
    with SessionLocal() as s:
        job = s.get(Job, job_id)
        job.status = "running"
        s.commit()
    r = c.post(f"/api/scan/sessions/{sid}/undo", headers=CSRF)
    assert r.status_code == 409
    assert r.json()["code"] == "UNDO_NOT_AVAILABLE"


# ---------------------------------------------------------------------------
# P0
# ---------------------------------------------------------------------------
def test_p0_scan_and_manual_sample(auth_client):
    c = auth_client
    sid = new_session(c, "p0", p0_batch_id=1)
    r = scan(c, sid, "9787567919358", sample_type="hospital_management")
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["action"] == "created"
    assert d["copy"] is None
    assert d["p0_sample"]["isbn13"] == "9787567919358"
    assert d["p0_sample"]["sample_type"] == "hospital_management"
    assert d["p0_sample"]["status"] == "pending"
    sid_sample_id = d["p0_sample"]["id"]
    eid = d["edition"]["id"]

    # 同一 ISBN 再次扫描 → 不重复创建样本/不重复查询
    r = scan(c, sid, "9787567919358", sample_type="hospital_management")
    assert r.json()["action"] == "duplicate" and r.json()["duplicate"] is True
    assert r.json()["p0_sample"]["id"] == sid_sample_id

    # P0 不占架位
    lv = c.get("/api/shelves/levels/A01").json()
    assert lv["book_count"] == 0
    with SessionLocal() as s:
        assert s.scalar(select(func.count(Copy.id))) == 0
        assert s.scalar(select(func.count(P0Sample.id))) == 1
        assert s.get(Edition, eid).info_status == INFO_QUERYING

    # 手动添加另一个样本
    r = c.post(
        "/api/p0/batches/1/samples",
        json={"isbn": "9787117221627", "sample_type": "hospital_management"},
        headers=CSRF,
    )
    assert r.status_code == 200, r.text
    assert r.json()["duplicate"] is False
    assert r.json()["sample"]["status"] == "pending"
    # 重复手动添加 → duplicate
    r = c.post(
        "/api/p0/batches/1/samples",
        json={"isbn": "9787117221627", "sample_type": "hospital_management"},
        headers=CSRF,
    )
    assert r.json()["duplicate"] is True

    detail = c.get("/api/p0/batches/1").json()
    assert detail["counts"]["total_scanned"] == 2
    assert detail["counts"]["pending_lookup"] == 2
    assert detail["metrics"]["categories_complete"] is False
    assert detail["conclusion"]["status"] == "in_progress"
    assert detail["conclusion"]["isbn_api"] == "undecided"


def test_p0_duplicate_undo_keeps_existing_sample(auth_client):
    """回归：P0 重复扫码的 entry 指向已有样本；撤销重复 entry 不能删除已有样本。"""
    c = auth_client
    sid = new_session(c, "p0", p0_batch_id=1)
    r = scan(c, sid, "9787567919358", sample_type="hospital_management")
    assert r.status_code == 200
    sample_id = r.json()["p0_sample"]["id"]
    job_id = r.json()["job"]["id"]
    # 重复扫描
    r = scan(c, sid, "9787567919358", sample_type="hospital_management")
    assert r.json()["duplicate"] is True
    dup_entry_id = r.json()["entry"]["id"]
    # 撤销重复 entry：只删 entry，已有样本与任务保留
    r = c.post(f"/api/scan/sessions/{sid}/undo", headers=CSRF)
    assert r.status_code == 200, r.text
    assert r.json()["undone_entry_id"] == dup_entry_id
    with SessionLocal() as s:
        assert s.get(P0Sample, sample_id) is not None
        assert s.get(Job, job_id) is not None
        assert s.scalar(select(func.count(P0Sample.id))) == 1
        assert s.scalar(select(func.count(ScanEntry.id))) == 1
    # 再撤销“新建样本”的 entry：任务仍 queued，可撤销并清理样本/书目
    r = c.post(f"/api/scan/sessions/{sid}/undo", headers=CSRF)
    assert r.status_code == 200, r.text
    with SessionLocal() as s:
        assert s.scalar(select(func.count(P0Sample.id))) == 0
        assert s.scalar(select(func.count(ScanEntry.id))) == 0
        assert s.get(Job, job_id).status == JOB_CANCELED


def test_p0_snapshot_verify_edit_and_export(auth_client):
    c = auth_client
    r = c.post(
        "/api/p0/batches/1/samples",
        json={"isbn": "9787567919358", "sample_type": "hospital_management"},
        headers=CSRF,
    )
    assert r.status_code == 200, r.text
    sample = r.json()["sample"]
    edition_id = sample["edition_id"]
    job_id = sample["job_id"]

    complete_lookup(edition_id, job_id, cost=0.026)

    detail = c.get("/api/p0/batches/1").json()
    s = detail["samples"][0]
    assert s["status"] == "ready", s
    assert s["info_status"] == "complete"
    assert s["auto_completed"] is True and s["auto_filled"] is True
    assert s["intervention_required"] is False
    assert s["cover_obtained"] is False and s["toc_obtained"] is False
    assert s["cost_estimate"] == 0.026
    assert s["duration_ms"] == 8000
    assert s["core_sources_ok"] is True and s["evidence_ok"] is True
    assert s["source_count"] == 1
    assert detail["metrics"]["verified_count"] == 0
    assert detail["metrics"]["auto_complete_rate"] == 1.0
    assert detail["metrics"]["avg_cost_cny"] == 0.026
    assert detail["conclusion"]["status"] == "in_progress"

    # 人工核对：版本正确，无需人工干预
    r = c.patch(
        f"/api/p0/samples/{sample['id']}",
        json={
            "correct_version": True,
            "intervention_required": False,
            "verification_note": "与实物一致",
            "expected_title": "医院评审与认证",
            "expected_edition": "第1版",
        },
        headers=CSRF,
    )
    assert r.status_code == 200, r.text
    verified = r.json()["sample"]
    assert verified["status"] == "verified"
    assert verified["correct_version"] is True
    assert verified["verified_by_name"] == "小林"
    assert verified["verified_at"] is not None
    assert verified["verification_note"] == "与实物一致"

    detail = c.get("/api/p0/batches/1").json()
    m = detail["metrics"]
    assert m["verified_count"] == 1
    assert m["correct_version_rate"] == 1.0
    assert m["wrong_auto_accepted_count"] == 0
    assert m["intervention_rate"] == 0.0
    assert m["categories_complete"] is False  # 仅 1 本，未达 50

    # 导出
    csv_r = c.get("/api/p0/batches/1/export.csv")
    assert csv_r.status_code == 200
    text = csv_r.content.decode("utf-8-sig")
    assert "医院评审与认证" in text and "版本正确" in text and "与实物一致" in text
    xlsx_r = c.get("/api/p0/batches/1/export.xlsx")
    assert xlsx_r.status_code == 200 and len(xlsx_r.content) > 3000
    assert xlsx_r.headers["content-type"].startswith("application/vnd.openxmlformats")

    # 人工改书目：已快照的 auto_completed 不变，但 intervention 标记为需要
    detail = c.get(f"/api/editions/{edition_id}").json()
    r = c.patch(
        f"/api/editions/{edition_id}",
        json={"version": detail["version"], "description": "人工补充简介"},
        headers=CSRF,
    )
    assert r.status_code == 200, r.text
    detail2 = r.json()
    assert "description" in detail2["manual_fields"]
    assert detail2["info_status"] == "complete"
    s2 = c.get("/api/p0/batches/1").json()["samples"][0]
    assert s2["auto_completed"] is True  # 快照保留自动完成口径
    assert s2["intervention_required"] is True
    assert s2["intervention_override"] is True


def test_edition_search_filters_and_cover(auth_client):
    c = auth_client
    r = c.post(
        "/api/p0/batches/1/samples",
        json={"isbn": "9787567919358", "sample_type": "hospital_management"},
        headers=CSRF,
    )
    sample = r.json()["sample"]
    complete_lookup(sample["edition_id"], sample["job_id"], cost=0.02)
    ed = c.get(f"/api/editions/{sample['edition_id']}").json()
    assert ed["info_status"] == "complete"
    assert ed["status_summary"] == "uncollected"
    assert ed["on_shelf_count"] == 0

    # 关键词 / ISBN（含连字符） / 作者 / 分类 / 标签
    assert c.get("/api/editions", params={"q": "医院评审"}).json()["total"] == 1
    isbn_hyphen = "978-7-5679-1935-8"
    j = c.get("/api/editions", params={"q": isbn_hyphen}).json()
    assert j["total"] == 1 and j["items"][0]["isbn13"] == "9787567919358"
    j = c.get("/api/editions", params={"q": "刘庭芳"}).json()
    assert j["total"] == 1
    j = c.get("/api/editions", params={"q": "协和医科大学"}).json()
    assert j["total"] == 1
    # 状态筛选
    assert c.get("/api/editions", params={"filter": "on_shelf"}).json()["total"] == 0
    assert c.get("/api/editions", params={"status": "uncollected"}).json()["total"] == 1
    assert c.get("/api/editions", params={"status": "on_shelf"}).json()["total"] == 0
    # 人工编辑分类/标签后可按分类/标签搜索
    r = c.patch(
        f"/api/editions/{sample['edition_id']}",
        json={"version": ed["version"], "category_l1": "医院管理", "category_l2": "等级评审", "tags": ["医院评审"]},
        headers=CSRF,
    )
    assert r.status_code == 200, r.text
    assert c.get("/api/editions", params={"q": "等级评审"}).json()["total"] == 1
    assert c.get("/api/editions", params={"q": "医院评审"}).json()["total"] == 1
    assert c.get("/api/editions", params={"category_l1": "医院管理"}).json()["total"] == 1
    assert c.get("/api/editions", params={"category_l1": "企业管理"}).json()["total"] == 0
    # 封面：未下载时 404；文字封面由前端生成
    assert c.get(f"/api/covers/{sample['edition_id']}").status_code == 404
    # 重点星标
    r = c.post(f"/api/editions/{sample['edition_id']}/key", json={"key_flag": True}, headers=CSRF)
    assert r.status_code == 200 and r.json()["edition"]["key_flag"] is True
    j = c.get("/api/editions", params={"filter": "key"}).json()
    assert j["total"] == 1
    r = c.post(f"/api/editions/{sample['edition_id']}/key", json={"key_flag": False}, headers=CSRF)
    assert r.json()["edition"]["key_flag"] is False
    # 分页
    j = c.get("/api/editions", params={"page": 1, "page_size": 1}).json()
    assert j["total"] == 1 and len(j["items"]) == 1


def test_edition_patch_conflict_and_manual_fields(auth_client):
    c = auth_client
    r = c.post(
        "/api/p0/batches/1/samples",
        json={"isbn": "9787117221627", "sample_type": "hospital_management"},
        headers=CSRF,
    )
    eid = r.json()["sample"]["edition_id"]
    detail = c.get(f"/api/editions/{eid}").json()
    version = detail["version"]
    # 版本冲突
    r = c.patch(f"/api/editions/{eid}", json={"version": version - 1, "title": "旧版本覆盖"}, headers=CSRF)
    assert r.status_code == 409 and r.json()["code"] == "VERSION_CONFLICT"
    # 正常编辑
    r = c.patch(
        f"/api/editions/{eid}",
        json={
            "version": version,
            "title": "医院院长手册",
            "authors": [{"name": "易利华", "role": "主编"}],
            "publisher": "人民卫生出版社",
            "publish_date": "2016",
            "edition_statement": "第1版",
            "pages": 204,
            "price": 58.0,
            "category_l1": "医院管理",
            "category_l2": "医院运营",
            "tags": ["医院评审", "新标签"],
        },
        headers=CSRF,
    )
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["title"] == "医院院长手册"
    assert d["pages"] == "204" and d["price"] == "58.0"
    assert d["authors"] == [{"name": "易利华", "role": "主编"}]
    assert d["category_l1"] == "医院管理" and d["category_l2"] == "医院运营"
    assert set(d["tags"]) == {"医院评审", "新标签"}
    assert d["info_status"] == "complete"
    assert {"title", "authors", "publisher", "publish_date", "edition_statement", "category_l1", "tags"} <= set(d["manual_fields"])
    # 人工编辑后，关联 P0 样本标记需人工干预
    sample = c.get("/api/p0/batches/1").json()["samples"][0]
    assert sample["intervention_required"] is True


def test_edition_refresh_and_budget(auth_client):
    c = auth_client
    r = c.post(
        "/api/p0/batches/1/samples",
        json={"isbn": "9787117221627", "sample_type": "hospital_management"},
        headers=CSRF,
    )
    sample = r.json()["sample"]
    edition_id = sample["edition_id"]
    job_id = sample["job_id"]
    complete_lookup(edition_id, job_id, cost=0.026)
    c.get("/api/p0/batches/1")  # 触发快照
    r = c.post(f"/api/editions/{edition_id}/refresh", headers=CSRF)
    assert r.status_code == 200, r.text
    assert r.json()["job"]["status"] == "queued"
    assert r.json()["edition"]["active_job"]["status"] == "queued"
    # 刷新会重置 P0 快照，样本回到查询中
    detail = c.get("/api/p0/batches/1").json()
    assert detail["samples"][0]["status"] == "pending"
    assert detail["counts"]["pending_lookup"] == 1

    # 预算用尽：设置首次建库预算为 0，新书目扫码不创建任务
    r = c.patch("/api/settings/ai", json={"first_build_budget_cny": 0}, headers=CSRF)
    assert r.status_code == 200 and r.json()["budget_paused"]["first_build"] is True
    sid = new_session(c, "continuous", "E01")
    r = scan(c, sid, "9787567919358")
    assert r.status_code == 200, r.text
    assert r.json()["budget_paused"] is True
    assert r.json()["job"] is None
    assert r.json()["edition"]["info_status"] == "pending_info"
    r = c.post(f"/api/editions/{r.json()['edition']['id']}/refresh", headers=CSRF)
    assert r.status_code == 409 and r.json()["code"] == "BUDGET_EXHAUSTED"
