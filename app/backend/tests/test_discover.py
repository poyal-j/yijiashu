"""V1.1 发现：月报生成/校验/去重、反馈、想买清单、重点候选、预算与自动调度。"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.config import get_settings
from app.models import AiUsage, AuditLog, Edition, KeyCandidate, Recommendation, ResearchReport, WishlistItem
from app.services import discover as discover_service
from tests.conftest import CSRF

BEIJING = timezone(timedelta(hours=8))
PUBLIC_URL = "https://www.pmph.com/books/10001"
PUBLIC_URL_2 = "https://www.cp.com.cn/books/20002"
PUBLIC_URL_3 = "https://book.douban.com/subject/30003"


def _isbn13(base12: str) -> str:
    total = sum(int(ch) * (1 if i % 2 == 0 else 3) for i, ch in enumerate(base12))
    return base12 + str((10 - total % 10) % 10)


ISBN_A = _isbn13("978711700001")
ISBN_B = _isbn13("978711700002")
ISBN_C = _isbn13("978711700003")
ISBN_D = _isbn13("978711700004")


def _create_edition(client, title: str) -> int:
    r = client.post("/api/editions/manual", json={"title": title, "shelf_level_code": "A01"}, headers=CSRF)
    assert r.status_code == 200, r.text
    return int(r.json()["edition"]["id"])


def _install_fake_ai(
    monkeypatch,
    *,
    content: dict | list | None = None,
    error: Exception | None = None,
    usage: dict | None = None,
):
    calls: list[dict] = []

    class FakeClient:
        def __init__(self, settings):
            self.settings = settings
            self.api_key = ""
            self.closed = False

        def set_api_key(self, key):
            self.api_key = key

        def chat_web_tools(self, messages, **kwargs):
            calls.append({"messages": messages, "kwargs": kwargs, "api_key": self.api_key})
            if error is not None:
                raise error
            payload = content if content is not None else {}
            return SimpleNamespace(
                content=payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False),
                usage=usage or {"prompt_tokens": 2000, "completion_tokens": 500, "prompt_cache_hit_tokens": 0},
                model="deepseek-flash",
            )

        def close(self):
            self.closed = True

    monkeypatch.setattr(discover_service, "DeepSeekClient", FakeClient)
    return calls


def _report_body(items=None, key_candidates=None, summary="本期检索到若干值得关注的新书与线索。") -> dict:
    return {
        "period": "2026-12",
        "summary": summary,
        "items": items or [],
        "key_candidates": key_candidates or [],
        "unresolved": [],
    }


def _generate(client, *, confirm: bool = True):
    return client.post("/api/discover/reports", json={"confirm": confirm}, headers=CSRF)


def _prepare_editions(client, db):
    e_existing = _create_edition(client, "医院管理导论")
    e_key = _create_edition(client, "医疗质量管理")
    e_have = _create_edition(client, "医院信息化")
    e_normal = _create_edition(client, "卫生经济学")
    db.expire_all()
    existing = db.get(Edition, e_existing)
    existing.isbn13 = ISBN_A
    key_ed = db.get(Edition, e_key)
    key_ed.key_flag = True
    key_ed.key_source = "manual"
    have_ed = db.get(Edition, e_have)
    have_ed.isbn13 = ISBN_C
    have_ed.ebook_status = "have"
    normal = db.get(Edition, e_normal)
    normal.isbn13 = ISBN_D
    db.commit()
    return e_existing, e_key, e_have, e_normal


def test_discover_requires_login(client):
    assert client.get("/api/discover").status_code == 401
    assert client.post("/api/discover/reports", json={"confirm": True}, headers=CSRF).status_code == 401


def test_generate_monthly_report_validates_filters_dedupes_and_never_auto_keys(auth_client, db, monkeypatch):
    e_existing, e_key, e_have, e_normal = _prepare_editions(auth_client, db)
    calls = _install_fake_ai(
        monkeypatch,
        content=_report_body(
            summary="本期聚焦医院管理新版与卫生经济学主题。",
            items=[
                {
                    "type": "new_edition",
                    "title": "医院管理导论（第2版）",
                    "authors": ["张三", "李四"],
                    "publisher": "人民卫生出版社",
                    "publish_date": "2026-11",
                    "edition": "第2版",
                    "isbn13": ISBN_B,
                    "source_urls": [PUBLIC_URL],
                    "reason": "馆藏《医院管理导论》的实质性修订版，新增 DRG 与绩效章节。",
                    "related_edition_ids": [e_existing, 99999],
                    "priority": 1,
                },
                {
                    "type": "author_new_work",
                    "title": "医院运营新论",
                    "authors": ["王五"],
                    "publisher": "中国协和医科大学出版社",
                    "publish_date": "2026-10-01",
                    "edition": None,
                    "isbn13": None,
                    "source_urls": [PUBLIC_URL_2],
                    "reason": "馆藏重点作者王五的新作，与医院运营方向相关。",
                    "related_edition_ids": [],
                    "priority": 2,
                },
                {
                    "type": "ebook_available",
                    "title": "卫生经济学（正版电子版）",
                    "authors": ["赵六"],
                    "publisher": "人民卫生出版社",
                    "publish_date": "2025",
                    "edition": None,
                    "isbn13": ISBN_D,
                    "source_urls": [PUBLIC_URL_3],
                    "reason": "馆藏《卫生经济学》已有出版社正版电子版线索。",
                    "related_edition_ids": [e_normal],
                    "priority": 2,
                },
                # 以下都应被服务端过滤
                {
                    "type": "subject_new_book",
                    "title": "无来源新书",
                    "authors": ["佚名"],
                    "publisher": None,
                    "publish_date": None,
                    "edition": None,
                    "isbn13": None,
                    "source_urls": [],
                    "reason": "没有来源，不可信",
                    "related_edition_ids": [],
                    "priority": 1,
                },
                {
                    "type": "subject_new_book",
                    "title": "医院管理导论",
                    "authors": ["张三"],
                    "publisher": None,
                    "publish_date": None,
                    "edition": "第2版",
                    "isbn13": None,
                    "source_urls": [PUBLIC_URL],
                    "reason": "已有同书名",
                    "related_edition_ids": [],
                    "priority": 2,
                },
                {
                    "type": "author_new_work",
                    "title": "另一本同名不同书",
                    "authors": ["张三"],
                    "publisher": None,
                    "publish_date": None,
                    "edition": None,
                    "isbn13": ISBN_A,
                    "source_urls": [PUBLIC_URL],
                    "reason": "已有同 ISBN",
                    "related_edition_ids": [],
                    "priority": 2,
                },
                {
                    "type": "subject_new_book",
                    "title": "内网来源新书",
                    "authors": ["张三"],
                    "publisher": None,
                    "publish_date": None,
                    "edition": None,
                    "isbn13": None,
                    "source_urls": ["http://192.168.1.5/book"],
                    "reason": "内网 URL 不接受",
                    "related_edition_ids": [],
                    "priority": 2,
                },
                {
                    "type": "new_edition",
                    "title": "医院管理导论（第2版）",
                    "authors": ["张三", "李四"],
                    "publisher": "人民卫生出版社",
                    "publish_date": "2026-11",
                    "edition": "第2版",
                    "isbn13": ISBN_B,
                    "source_urls": [PUBLIC_URL],
                    "reason": "重复条目",
                    "related_edition_ids": [e_existing],
                    "priority": 2,
                },
                {
                    "type": "ebook_available",
                    "title": "医院信息化（电子版）",
                    "authors": [],
                    "publisher": None,
                    "publish_date": None,
                    "edition": None,
                    "isbn13": ISBN_C,
                    "source_urls": [PUBLIC_URL],
                    "reason": "已有电子版，不应再推荐",
                    "related_edition_ids": [e_have],
                    "priority": 2,
                },
            ],
            key_candidates=[
                {"edition_id": e_normal, "reason": "馆藏卫生经济学重要且与本月关注方向一致。", "source_urls": [PUBLIC_URL]},
                {"edition_id": e_key, "reason": "已是重点，不应重复候选。", "source_urls": [PUBLIC_URL]},
                {"edition_id": 99999, "reason": "不存在的书目。", "source_urls": [PUBLIC_URL]},
                {"edition_id": e_normal, "reason": "重复候选。", "source_urls": [PUBLIC_URL]},
            ],
        ),
    )
    r = _generate(auth_client)
    assert r.status_code == 200, r.text
    data = r.json()
    report = data["report"]
    assert report["status"] == "succeeded"
    assert report["trigger"] == "manual" and report["is_official"] is False
    assert report["counts"]["items"] == 3
    assert report["counts"]["by_type"]["new_edition"] == 1
    assert report["counts"]["by_type"]["author_new_work"] == 1
    assert report["counts"]["by_type"]["ebook_available"] == 1
    assert report["cost_estimate"] > 0
    assert report["summary"].startswith("本期聚焦")
    dropped = report["counts"]["dropped"]
    assert dropped["missing_source"] == 1
    assert dropped["invalid_source"] == 1
    assert dropped["already_in_catalog"] >= 2
    assert dropped["duplicate_in_report"] == 1
    assert dropped["ebook_already_have"] == 1
    assert dropped["candidate_already_key"] == 1
    assert dropped["candidate_edition_not_found"] == 1
    assert dropped["candidate_duplicate_candidate"] == 1

    recs = data["recommendations"]
    assert len(recs) == 3
    by_title = {rec["title"]: rec for rec in recs}
    nv = by_title["医院管理导论（第2版）"]
    assert nv["source_urls"] == [PUBLIC_URL] and nv["source_hosts"] == ["www.pmph.com"]
    assert nv["related_editions"][0]["id"] == e_existing
    assert nv["priority"] == 1 and nv["status"] == "active"
    assert {r["type"] for r in recs} == {"new_edition", "author_new_work", "ebook_available"}
    assert all(rec["source_urls"] for rec in recs)

    # 重点候选：只有有效的一条进入 pending；生成月报绝不自动改星标
    candidates = data["key_candidates"]
    assert len(candidates) == 1
    assert candidates[0]["edition_id"] == e_normal
    assert candidates[0]["status"] == "pending"
    assert candidates[0]["edition"]["title"] == "卫生经济学"
    db.expire_all()
    normal = db.get(Edition, e_normal)
    assert normal.key_flag is False and normal.key_source is None
    assert db.get(Edition, e_key).key_flag is True

    # AI 调用注入独立 Key，并带联网工具与馆藏上下文
    assert len(calls) == 1
    assert calls[0]["api_key"] == "sk-test-not-a-real-key"
    assert calls[0]["kwargs"].get("max_tokens") == 4096
    prompt_text = "\n".join(m["content"] for m in calls[0]["messages"])
    assert "医院管理导论" in prompt_text and "卫生经济学" in prompt_text
    assert "key_candidates" in prompt_text and "source_urls" in prompt_text

    # 用量记入月度桶（purpose=monthly_research），审计记录（无密钥）
    usage = db.scalars(select(AiUsage).where(AiUsage.purpose == "monthly_research")).all()
    assert len(usage) == 1
    assert usage[0].budget_bucket == "monthly" and usage[0].job_id is None
    assert abs(float(usage[0].cost_estimate) - float(report["cost_estimate"])) < 1e-9
    audit = db.scalars(select(AuditLog).where(AuditLog.action == "discover.report.generate")).all()
    assert len(audit) == 1
    assert audit[0].after_json["status"] == "succeeded"
    assert "sk-test" not in json.dumps(audit[0].after_json, ensure_ascii=False)

    # 再次手动生成：不自动变成 official；与上一次重复的推荐会被去重
    r2 = _generate(auth_client)
    assert r2.status_code == 200, r2.text
    report2 = r2.json()["report"]
    assert report2["id"] != report["id"] and report2["is_official"] is False
    assert report2["status"] in {"empty", "succeeded"}
    # 上次有效的 3 条指纹全部重复；候选已过期但唯一有效候选的 edition 仍未 key → 可能仍进入候选
    assert report2["counts"]["dropped"].get("already_recommended", 0) >= 3
    # 报告列表与概览
    overview = auth_client.get("/api/discover").json()
    assert overview["report"]["report"]["id"] == report2["id"]
    assert len(overview["reports"]) == 2
    assert overview["monthly"]["monthly_spent_cny"] >= report["cost_estimate"]
    assert overview["pending_key_candidates"] >= 1


def test_report_feedback_wishlist_and_key_candidate_flow(auth_client, db, monkeypatch):
    e_existing, e_key, e_have, e_normal = _prepare_editions(auth_client, db)
    _install_fake_ai(
        monkeypatch,
        content=_report_body(
            items=[
                {
                    "type": "new_edition",
                    "title": "医院管理导论（第2版）",
                    "authors": ["张三"],
                    "publisher": "人民卫生出版社",
                    "publish_date": "2026-11",
                    "edition": "第2版",
                    "isbn13": ISBN_B,
                    "source_urls": [PUBLIC_URL],
                    "reason": "修订版",
                    "related_edition_ids": [e_existing],
                    "priority": 1,
                },
                {
                    "type": "author_new_work",
                    "title": "医院运营新论",
                    "authors": ["王五"],
                    "publisher": "中国协和医科大学出版社",
                    "publish_date": "2026-10",
                    "edition": None,
                    "isbn13": None,
                    "source_urls": [PUBLIC_URL_2],
                    "reason": "作者新作",
                    "related_edition_ids": [],
                    "priority": 2,
                },
            ],
            key_candidates=[
                {"edition_id": e_normal, "reason": "值得设为重点", "source_urls": [PUBLIC_URL]},
            ],
        ),
    )
    r = _generate(auth_client)
    assert r.status_code == 200, r.text
    data = r.json()
    rec1, rec2 = data["recommendations"]
    candidate = data["key_candidates"][0]

    # 想买 → 推荐 wanted + 想买清单新增 + 审计
    want = auth_client.post(
        f"/api/discover/recommendations/{rec1['id']}/feedback", json={"decision": "want"}, headers=CSRF
    )
    assert want.status_code == 200, want.text
    wdata = want.json()
    assert wdata["report"]["recommendations"][0]["status"] == "wanted"
    assert wdata["report"]["recommendations"][0]["feedback"] == "want"
    assert wdata["report"]["recommendations"][0]["wishlist_item_id"] is not None
    assert wdata["wishlist_counts"]["wanted"] == 1
    assert "sk-test" not in want.text  # 响应不含 API Key
    wish = auth_client.get("/api/discover/wishlist").json()
    assert len(wish["items"]) == 1
    item = wish["items"][0]
    assert item["source"] == "monthly" and item["recommendation_id"] == rec1["id"]
    assert item["status"] == "wanted" and item["title"] == "医院管理导论（第2版）"
    assert item["source_url"] == PUBLIC_URL

    # 忽略 → 推荐 ignored；已购买联动保留（这里还是 wanted，所以移除想买项）
    ignore = auth_client.post(
        f"/api/discover/recommendations/{rec1['id']}/feedback", json={"decision": "ignore"}, headers=CSRF
    )
    assert ignore.status_code == 200, ignore.text
    ignore_data = ignore.json()
    assert ignore_data["report"]["recommendations"][0]["status"] == "ignored"
    assert ignore_data["report"]["recommendations"][0]["wishlist_item_id"] is None
    assert ignore_data["wishlist_counts"]["wanted"] == 0
    assert db.scalars(select(WishlistItem).where(WishlistItem.recommendation_id == rec1["id"])).all() == []

    # 再想买 → 重新创建清单项；然后已购买
    want2 = auth_client.post(
        f"/api/discover/recommendations/{rec1['id']}/feedback", json={"decision": "want"}, headers=CSRF
    )
    assert want2.status_code == 200
    item_id = want2.json()["report"]["recommendations"][0]["wishlist_item_id"]
    assert item_id is not None
    patch = auth_client.patch(f"/api/discover/wishlist/{item_id}", json={"status": "purchased", "note": "已下单"}, headers=CSRF)
    assert patch.status_code == 200, patch.text
    assert patch.json()["item"]["status"] == "purchased"
    assert patch.json()["item"]["purchased_by_name"]
    # 已购买后再忽略：清单项保留（已购记录）
    ignore2 = auth_client.post(
        f"/api/discover/recommendations/{rec1['id']}/feedback", json={"decision": "ignore"}, headers=CSRF
    )
    assert ignore2.status_code == 200
    assert ignore2.json()["report"]["recommendations"][0]["status"] == "ignored"
    assert ignore2.json()["report"]["recommendations"][0]["wishlist_status"] == "purchased"
    assert db.get(WishlistItem, item_id) is not None

    # 忽略另一条
    r_ignore = auth_client.post(
        f"/api/discover/recommendations/{rec2['id']}/feedback", json={"decision": "ignore"}, headers=CSRF
    )
    assert r_ignore.status_code == 200
    assert r_ignore.json()["report"]["recommendations"][1]["status"] == "ignored"

    # 重点候选：待确认 → 设为重点（人工决定后才改星标，来源 ai_candidate）
    cands = auth_client.get("/api/discover/key-candidates").json()
    assert cands["pending_count"] == 1
    assert cands["items"][0]["edition"]["title"] == "卫生经济学"
    decided = auth_client.post(
        f"/api/discover/key-candidates/{candidate['id']}/decide", json={"decision": "key"}, headers=CSRF
    )
    assert decided.status_code == 200, decided.text
    ddata = decided.json()
    assert ddata["candidate"]["status"] == "keyed"
    assert ddata["edition"]["key_flag"] is True
    assert ddata["pending_count"] == 0
    db.expire_all()
    normal = db.get(Edition, e_normal)
    assert normal.key_flag is True and normal.key_source == "ai_candidate"
    assert normal.version >= 2
    key_audit = db.scalars(select(AuditLog).where(AuditLog.action == "edition.key")).all()
    assert len(key_audit) == 1 and key_audit[0].after_json["via"] == "ai_candidate"
    # 已处理候选不可重复决定
    again = auth_client.post(
        f"/api/discover/key-candidates/{candidate['id']}/decide", json={"decision": "key"}, headers=CSRF
    )
    assert again.status_code == 409 and again.json()["code"] == "KEY_CANDIDATE_DECIDED"

    # 另建一条待确认候选测试“忽略”
    db.expire_all()
    report = db.scalars(select(ResearchReport)).first()
    other = KeyCandidate(
        report_id=report.id, edition_id=e_existing, reason="可忽略候选", source_urls_json=[PUBLIC_URL], status="pending"
    )
    db.add(other)
    db.commit()
    dismiss = auth_client.post(
        f"/api/discover/key-candidates/{other.id}/decide", json={"decision": "dismiss"}, headers=CSRF
    )
    assert dismiss.status_code == 200, dismiss.text
    assert dismiss.json()["candidate"]["status"] == "dismissed"
    db.expire_all()
    assert db.get(Edition, e_existing).key_flag is False

    # 发现审计有记录（不含 Key）
    actions = {row.action for row in db.scalars(select(AuditLog)).all()}
    assert {"discover.recommendation.feedback", "discover.wishlist.update", "discover.key_candidate.decide"} <= actions


def test_wishlist_manual_crud_and_validation(auth_client, db):
    # 手动添加 + 重复轻量去重
    r = auth_client.post(
        "/api/discover/wishlist",
        json={
            "title": "医院战略管理",
            "authors": ["阿明"],
            "publisher": "人民卫生出版社",
            "isbn13": "978-7-117-00000-1",
            "source_url": PUBLIC_URL,
            "note": "同事推荐",
        },
        headers=CSRF,
    )
    assert r.status_code == 200, r.text
    assert r.json()["created"] is True
    item = r.json()["item"]
    assert item["source"] == "manual" and item["status"] == "wanted"
    assert item["authors"] == ["阿明"] and item["isbn13"] == "9787117000001"
    dup = auth_client.post("/api/discover/wishlist", json={"title": " 医院战略管理 "}, headers=CSRF)
    assert dup.status_code == 200 and dup.json()["created"] is False
    assert dup.json()["item"]["id"] == item["id"]

    # 已购买（再改回想买）
    p = auth_client.patch(f"/api/discover/wishlist/{item['id']}", json={"status": "purchased"}, headers=CSRF)
    assert p.status_code == 200 and p.json()["item"]["status"] == "purchased"
    assert p.json()["item"]["purchased_at"] is not None
    back = auth_client.patch(f"/api/discover/wishlist/{item['id']}", json={"status": "wanted"}, headers=CSRF)
    assert back.status_code == 200 and back.json()["item"]["purchased_at"] is None

    # 校验
    bad_url = auth_client.post(
        "/api/discover/wishlist", json={"title": "X", "source_url": "javascript:alert(1)"}, headers=CSRF
    )
    assert bad_url.status_code == 400 and bad_url.json()["code"] == "VALIDATION_ERROR"
    bad_isbn = auth_client.post("/api/discover/wishlist", json={"title": "Y", "isbn13": "abc"}, headers=CSRF)
    assert bad_isbn.status_code == 400
    empty = auth_client.post("/api/discover/wishlist", json={"title": "   "}, headers=CSRF)
    assert empty.status_code == 400 and empty.json()["code"] == "VALIDATION_ERROR"

    # 删除
    d = auth_client.delete(f"/api/discover/wishlist/{item['id']}", headers=CSRF)
    assert d.status_code == 200 and d.json()["deleted"] is True
    assert auth_client.get("/api/discover/wishlist").json()["items"] == []
    audit = db.scalars(select(AuditLog).where(AuditLog.action == "discover.wishlist.delete")).all()
    assert len(audit) == 1


def test_report_empty_and_failed_states(auth_client, db, monkeypatch):
    _install_fake_ai(monkeypatch, content=_report_body(items=[], key_candidates=[], summary="本月未检索到可靠新书。"))
    r = _generate(auth_client)
    assert r.status_code == 200, r.text
    assert r.json()["report"]["status"] == "empty"
    assert r.json()["recommendations"] == [] and r.json()["key_candidates"] == []
    assert r.json()["report"]["summary"].startswith("本月未检索")

    # AI 抛错：失败报告保留；错误信息脱敏（不泄漏 Key）
    _install_fake_ai(monkeypatch, error=RuntimeError("upstream boom, key=sk-test-not-a-real-key"))
    r2 = _generate(auth_client)
    assert r2.status_code == 200, r2.text
    report = r2.json()["report"]
    assert report["status"] == "failed"
    assert "boom" in (report["error"] or "")
    assert "sk-test-not-a-real-key" not in json.dumps(r2.json(), ensure_ascii=False)
    assert report["cost_estimate"] == 0
    assert r2.json()["recommendations"] == []

    # 非法 JSON
    _install_fake_ai(monkeypatch, content="这不是 JSON，只是一段说明")
    r3 = _generate(auth_client)
    assert r3.status_code == 200
    assert r3.json()["report"]["status"] == "failed"
    assert "JSON" in (r3.json()["report"]["error"] or "")


def test_report_budget_and_key_preconditions(auth_client, db, monkeypatch):
    _install_fake_ai(monkeypatch, content=_report_body(items=[], key_candidates=[]))
    # 未确认 → 400，且未创建报告/未调用 AI
    r = _generate(auth_client, confirm=False)
    assert r.status_code == 400 and r.json()["code"] == "CONFIRM_REQUIRED"
    assert db.scalars(select(ResearchReport)).all() == []
    assert db.scalars(select(AiUsage)).all() == []

    # 月度预算 0 → 失败报告，不调用 AI
    patch = auth_client.patch("/api/settings/ai", json={"monthly_budget_cny": 0}, headers=CSRF)
    assert patch.status_code == 200, patch.text
    r2 = _generate(auth_client)
    assert r2.status_code == 200, r2.text
    report = r2.json()["report"]
    assert report["status"] == "failed" and "月度预算" in report["error"]
    assert report["cost_estimate"] == 0
    assert db.scalars(select(AiUsage)).all() == []

    # 恢复预算，但未配置 Key → 失败报告
    auth_client.patch("/api/settings/ai", json={"monthly_budget_cny": 10}, headers=CSRF)
    monkeypatch.setattr(discover_service, "resolve_api_key_safe", lambda session: (None, "none"))
    r3 = _generate(auth_client)
    assert r3.status_code == 200, r3.text
    assert r3.json()["report"]["status"] == "failed"
    assert "API Key" in r3.json()["report"]["error"]


def test_research_settings_patch_and_validation(auth_client):
    current = auth_client.get("/api/settings/ai").json()
    assert current["research_enabled"] is True
    assert current["research_day"] == 1 and current["research_hour"] == 2
    assert current["research_focuses"] == []
    patch = auth_client.patch(
        "/api/settings/ai",
        json={
            "research_enabled": True,
            "research_day": 15,
            "research_hour": 3,
            "research_focuses": [" 医院管理:5 ", "医疗政策", "医院管理:5", "", "医疗信息化:3"],
        },
        headers=CSRF,
    )
    assert patch.status_code == 200, patch.text
    body = patch.json()
    assert body["research_day"] == 15 and body["research_hour"] == 3
    assert body["research_focuses"] == ["医院管理:5", "医疗政策", "医疗信息化:3"]
    # 越界校验
    bad = auth_client.patch("/api/settings/ai", json={"research_day": 29}, headers=CSRF)
    assert bad.status_code == 422
    bad_hour = auth_client.patch("/api/settings/ai", json={"research_hour": 24}, headers=CSRF)
    assert bad_hour.status_code == 422
    # 关闭自动月报
    off = auth_client.patch("/api/settings/ai", json={"research_enabled": False}, headers=CSRF)
    assert off.json()["research_enabled"] is False


def test_auto_scheduler_due_once_and_respects_disabled(auth_client, db, monkeypatch):
    # 确保只测试调度逻辑：使用假 AI
    _install_fake_ai(monkeypatch, content=_report_body(items=[], key_candidates=[], summary="自动月报测试"))
    settings = get_settings()
    due = datetime(2026, 12, 1, 2, 5, tzinfo=BEIJING)
    # 12 月 1 日 01:00 未到时间
    early = discover_service.maybe_run_scheduled_research(now=due.replace(hour=1), settings=settings)
    assert early["ran"] is False and early["reason"] == "not_due"
    # 12 月 2 日不补跑
    next_day = discover_service.maybe_run_scheduled_research(now=due + timedelta(days=1), settings=settings)
    assert next_day["ran"] is False and next_day["reason"] == "not_due"
    # 到点生成 official 报告
    run = discover_service.maybe_run_scheduled_research(now=due, settings=settings)
    assert run["ran"] is True and run["reason"] == "generated", run
    assert run["report_status"] == "empty"
    report = db.get(ResearchReport, run["report_id"])
    assert report is not None and report.is_official is True and report.trigger == "auto"
    assert report.created_by is None and report.period == "2026-12"
    # 同月再次检查：already_done，不重复调用 AI
    run2 = discover_service.maybe_run_scheduled_research(now=due + timedelta(minutes=5), settings=settings)
    assert run2["ran"] is False and run2["reason"] == "already_done"
    assert len(db.scalars(select(ResearchReport)).all()) == 1

    # 关闭自动月报后跳过（用新的月份避免 already_done 干扰；修改配置 day=1，仍选下一月 1 日）
    auth_client.patch("/api/settings/ai", json={"research_enabled": False}, headers=CSRF)
    disabled = discover_service.maybe_run_scheduled_research(now=datetime(2027, 1, 1, 3, 0, tzinfo=BEIJING), settings=settings)
    assert disabled["ran"] is False and disabled["reason"] == "disabled"


def test_auto_scheduler_budget_failure_is_visible_and_marks_official(auth_client, db, monkeypatch):
    _install_fake_ai(monkeypatch, content=_report_body(items=[], key_candidates=[]))
    auth_client.patch("/api/settings/ai", json={"monthly_budget_cny": 0}, headers=CSRF)
    settings = get_settings()
    run = discover_service.maybe_run_scheduled_research(now=datetime(2026, 12, 1, 2, 5, tzinfo=BEIJING), settings=settings)
    assert run["ran"] is True and run["report_status"] == "failed", run
    assert "月度预算" in (run["error"] or "")
    report = db.get(ResearchReport, run["report_id"])
    assert report is not None and report.is_official is True and report.status == "failed"
    # 不重复生成
    again = discover_service.maybe_run_scheduled_research(now=datetime(2026, 12, 1, 2, 6, tzinfo=BEIJING), settings=settings)
    assert again["ran"] is False and again["reason"] == "already_done"
